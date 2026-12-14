"""实用工具 · 内部认证证书生成器页（协议文档录入 → 字段匹配 → 复核 → 出证书）。

交互分五步：
1. 导入协议文档（txt / md / docx / pdf）或 xlsx 填写表，也可直接粘贴正文；
2. 自动匹配编号、作品、署名、期限、双方确认等字段，以及文档里的「□」勾选状态；
3. 在「选项复核」区人工核对勾选（自动匹配到的项带「已匹配」标记）；
4. 在「作品图片」区导入作品图，默认自动合成水印；「证书记录」区可回填以往证书数据；
5. 生成两页证书（证书页 + 图片页），导出 PNG 300dpi 与合并 PDF。

界面只做表单、预览与调用；解析、渲染、导出在 `toolbox/certificate_engine.py`，
历史存储在 `toolbox/certificate_history.py`（只存数据，不存图片），页面不重复业务逻辑。
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path

from PySide6.QtCore import QDate, QEvent, QRegularExpression, Qt, QTimer, QUrl
from PySide6.QtGui import (
    QDesktopServices, QFont, QImage, QIntValidator, QPixmap, QRegularExpressionValidator,
)
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDateEdit, QDialog, QDialogButtonBox, QFileDialog, QFrame,
    QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QMenu,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QRadioButton, QScrollArea, QSplitter,
    QSizePolicy, QTabWidget, QVBoxLayout, QWidget,
)
from PIL import Image as PILImage

from gui_qt import theme
from gui_qt.common import post_to_main, run_bg
from gui_qt.pages.base import BasePage
from toolbox import certificate_engine as engine
from toolbox import certificate_evidence, certificate_history, certificate_prefixes
from toolbox.config_manager import export_output_dir, get_config_dir

_CONFIG_SECTION = "certificate_maker"
_PREVIEW_MAX_WIDTH = 3600     # 上限，避免超宽屏拉得过大
_PREVIEW_BASE_WIDTH = 1700    # 「100%」对应的预览宽度
_TEXT_FIELDS = (
    ("title", "作品标题", "协议第一条第 1.1 项"),
    ("project_name", "歌曲 / 项目", "作品对应歌曲或项目名称，如有则填"),
    ("author_name", "授权方圈名", "姓名 / 圈名"),
    ("author_contact", "联系方式", "邮箱 / 微信 / 其他常用联系方式"),
    ("manager_rep", "管理组代表", "被授权方管理组代表 / 负责人"),
    ("contact_person", "对接人", "被授权方对接人"),
    ("lead_designer", "主要设计人", "附件一文字填写项"),
    ("co_designers", "协作设计人", "多人用顿号分隔，如有则填"),
)
_WM_FIELDS = (
    ("wm_author", "图片中署名", "留空自动同授权方圈名"),
    ("wm_lead", "图中主要设计人", "留空自动同主要设计人"),
    ("wm_co", "图中协作设计人", "留空自动同协作设计人"),
    ("wm_title", "图中作品名", "留空自动同作品标题"),
    ("wm_archive_no", "图中认证号", "留空自动同内部认证号"),
    ("wm_other", "其他约定标识", "如有则填"),
    ("credit_note", "署名写法说明（选填）", "如：圈名 / ID / 固定格式"),
    ("watermark_file", "水印样件文件名", "导出后自动填"),
)
_DATE_FIELDS = (
    ("period_start", "授权起始", "YYYY-MM-DD"),
    ("period_end", "授权截止", "YYYY-MM-DD"),
    ("author_sign_date", "授权方确认", "留空按今天"),
    ("licensee_sign_date", "被授权方确认", "留空按今天"),
    ("renew_until", "续签至", "状态为「已续签」时填写"),
    ("issue_date", "签发日期", "留空按今天"),
)
_SIGN_FIELDS = (
    ("licensee", "签发方", "默认封茗囧菌数据汇总库管理组"),
    ("signer", "签发方代表", "签名 / 电子章，可留空"),
    ("author_sign", "授权方确认", "签名 / 圈名，留空同圈名"),
    ("licensee_rep_sign", "被授权方代表", "签名"),
    ("confirm_archive_no", "确认认证号", "留空同内部认证号"),
)
_CERT_FIELDS = (
    ("cert_title", "载明作品标题", "留空同作品标题"),
    ("cert_type", "载明作品类型", "留空同作品类型"),
    ("cert_author", "载明授权方", "留空同授权方圈名"),
    ("cert_lead", "载明主要设计人", "留空同主要设计人"),
    ("cert_co", "载明协作设计人", "留空同协作设计人"),
    ("cert_period_start", "载明起始日", "留空同授权起始"),
    ("cert_period_end", "载明届满日", "留空同授权截止"),
)
_OTHER_EDITS = {
    "art_type": ("art_type_other", "自定义类型", "选择「其他」后填写，如网站、文档、音频"),
    "sample_format": ("sample_other", "其他格式", "样本格式选「其他」时填写"),
    "image_format": ("image_other", "其他格式", "图片格式选「其他」时填写"),
    "usage_places": ("usage_other", "其他位置", "使用位置选「其他」时填写具体位置"),
}
_WM_CHECK_FIELDS = {
    "授权方署名/圈名": "wm_author",
    "主要设计人署名": "wm_lead",
    "协作设计人署名": "wm_co",
    "作品标题/项目名称": "wm_title",
    "内部认证号": "wm_archive_no",
    "其他约定标识": "wm_other",
}

# 必填标记：REQUIRED 判红框；AUTO 只标星（留空由回落值补齐）
_REQUIRED_KEYS = {key for key, _label in engine.REQUIRED_FIELDS}
_AUTO_REQUIRED_KEYS = {
    "watermark_file", "wm_author", "wm_lead", "author_sign", "confirm_archive_no",
    "cert_title", "cert_type", "cert_author", "cert_lead", "cert_period_start",
    "cert_period_end", "issue_date", "signer", "renew_until",
}
_GROUP_REQUIRED_KEYS = {"art_type", "sample_format", "image_format", "cert_status"}


def _danger() -> str:
    """当前主题的危险色（用于富文本；QSS 用 theme(danger) 随主题重绘）。"""
    return theme.color("danger")


def _invalid_qss() -> str:
    # 用当前主题的实色：QSS 的 palette(bright-text) 在部分 Qt 版本不生效
    return f"border: 2px solid {_danger()}; border-radius: 3px;"


def _field_label(text: str, key: str = "") -> QLabel:
    """必填字段标签：红色 * 标记；自动回落的字段提示「留空自动带出」。"""
    if key in _REQUIRED_KEYS or key == "art_type_other":
        label = QLabel(f'{text} <span style="color:{_danger()};">*</span>')
        label.setTextFormat(Qt.RichText)
        label.setToolTip("选择「其他」时必填" if key == "art_type_other" else "必填项")
        return label
    if key in _AUTO_REQUIRED_KEYS:
        label = QLabel(f'{text} <span style="color:{_danger()};">*</span>')
        label.setTextFormat(Qt.RichText)
        label.setToolTip("必填，留空自动带出")
        return label
    return QLabel(text)


def _card(title: str) -> tuple[QFrame, QVBoxLayout]:
    """卡片容器：base 底 + 细边框，正文从 12px 内边距开始。"""
    frame = QFrame()
    frame.setObjectName("certCard")
    frame.setStyleSheet(
        "#certCard { background: palette(base); border: 1px solid palette(shadow);"
        " border-radius: 6px; }"
    )
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(12, 10, 12, 12)
    layout.setSpacing(8)
    label = QLabel(title)
    label.setStyleSheet("font-size: 13px; font-weight: bold; color: palette(window-text);")
    layout.addWidget(label)
    return frame, layout


def _hint(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
    return label


class _PrefixListWidget(QListWidget):
    """前缀单选列表，重点击、空白点击及 Esc 均可取消当前选择。"""

    def clear_current_selection(self) -> None:
        self.setCurrentRow(-1)
        self.clearSelection()

    def mousePressEvent(self, event):  # noqa: N802 - Qt 命名
        if event.button() == Qt.MouseButton.LeftButton:
            item = self.itemAt(event.position().toPoint())
            if item is None or item.isSelected():
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                self.clear_current_selection()
                event.accept()
                return
        super().mousePressEvent(event)

    def keyPressEvent(self, event):  # noqa: N802 - Qt 命名
        if event.key() == Qt.Key.Key_Escape:
            self.clear_current_selection()
            event.accept()
            return
        super().keyPressEvent(event)


class DateField(QDateEdit):
    """带下拉日历的日期输入；留空时显示空串（用最小日期当哨兵）。

    对外保持 QLineEdit 风格的 `text()` / `setText()`，页面其余读写逻辑不用改。
    """

    EMPTY = QDate(1900, 1, 1)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setCalendarPopup(True)
        self.setDisplayFormat("yyyy-MM-dd")
        self.setMinimumDate(self.EMPTY)
        self.setMaximumDate(QDate(2100, 12, 31))
        self.setSpecialValueText("")
        self.setDate(self.EMPTY)
        self.setToolTip("点右侧箭头用日历选择；留空表示不填")

    def text(self) -> str:  # noqa: D401 - 兼容 QLineEdit 用法
        current = self.date()
        return "" if current == self.EMPTY else current.toString("yyyy-MM-dd")

    def setText(self, value: str) -> None:  # noqa: N802 - 兼容 QLineEdit 用法
        text = str(value or "").strip()
        parsed = QDate.fromString(text[:10], "yyyy-MM-dd")
        self.setDate(parsed if parsed.isValid() and parsed != self.EMPTY
                     else self.EMPTY)


class TextPasteDialog(QDialog):
    """粘贴协议正文的对话框（不弹系统原生输入框）。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("粘贴协议正文")
        self.resize(720, 560)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        layout.addWidget(_hint("粘贴整份协议（正文 + 附件一/三），自动匹配字段与 □ 勾选状态。"
                               "已填好的 Excel 填写表请用工具栏「导入文档」。"))
        self.editor = QPlainTextEdit()
        self.editor.setPlaceholderText("在此粘贴协议全文…")
        layout.addWidget(self.editor, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("解析")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def text(self) -> str:
        return self.editor.toPlainText()


class EvidenceExportDialog(QDialog):
    """一次性证据导出口令与补充材料，不保存口令或更改历史。"""

    def __init__(self, record: dict | list[dict], parent=None):
        super().__init__(parent)
        self.setWindowTitle("加密导出证据")
        self.resize(720, 520)
        self.setMinimumSize(420, 300)
        self.extra_files: list[str] = []
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        records = record if isinstance(record, list) else [record]
        batch = len(records) > 1
        first = records[0]
        label = QLabel(f"将 {len(records)} 条证书记录合并导出为一个加密包" if batch else
                       f"{first.get('title') or '未命名作品'}\n"
                       f"{first.get('archive_no') or '未编号'} · 修订 {first.get('revision') or 1}")
        label.setWordWrap(True)
        layout.addWidget(label)
        if batch:
            summary = QPlainTextEdit()
            summary.setReadOnly(True)
            summary.setPlainText("\n".join(
                f"{index}. {item.get('title') or '未命名作品'} · "
                f"{item.get('archive_no') or '未编号'} · 修订 {item.get('revision') or 1}"
                for index, item in enumerate(records, 1)))
            summary.setMaximumHeight(100)
            layout.addWidget(summary)
        layout.addWidget(_hint("导出所选记录的字段、可用文件和校验清单。旧记录未留存的材料会标为缺失；"
                               + ("每条记录的材料分别存放；补充材料请单条导出时添加。" if batch else
                                  "本次补选材料会单独注明来源，不使用当前表单中的图片。")))
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setMaxLength(128)
        self.password_edit.setPlaceholderText("设置导出密码（12–128 位）")
        self.confirm_edit = QLineEdit()
        self.confirm_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm_edit.setMaxLength(128)
        self.confirm_edit.setPlaceholderText("再次输入导出密码")
        layout.addWidget(QLabel("导出密码"))
        layout.addWidget(self.password_edit)
        layout.addWidget(QLabel("确认密码"))
        layout.addWidget(self.confirm_edit)
        self.validation_label = _hint("请妥善保管密码；软件不保存，也无法找回。")
        layout.addWidget(self.validation_label)
        self.files_label = _hint("未补选材料")
        self.files_label.setVisible(not batch)
        layout.addWidget(self.files_label)
        actions = QHBoxLayout()
        add_btn = QPushButton("补充材料")
        add_btn.clicked.connect(self._pick_files)
        actions.addWidget(add_btn)
        clear_btn = QPushButton("清除补选")
        clear_btn.clicked.connect(self._clear_files)
        actions.addWidget(clear_btn)
        add_btn.setVisible(not batch)
        clear_btn.setVisible(not batch)
        actions.addStretch(1)
        layout.addLayout(actions)
        layout.addWidget(_hint("文件内容使用 AES-256 ZIP 加密；包内只显示通用文件名。"
                               "支持 PDF、Word、表格、常见图片及文本，总计不超过 64 MiB。"))
        layout.addStretch(1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel
                                   | QDialogButtonBox.StandardButton.Save)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.save_button = buttons.button(QDialogButtonBox.StandardButton.Save)
        self.save_button.setText("加密导出")
        self.save_button.setProperty("variant", "primary")
        self.save_button.setEnabled(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignAbsolute)
        self.password_edit.textChanged.connect(self._validate)
        self.confirm_edit.textChanged.connect(self._validate)

    def _validate(self):
        password = self.password_edit.text()
        valid = 12 <= len(password) <= 128 and bool(password.strip())
        matched = password == self.confirm_edit.text()
        self.save_button.setEnabled(valid and matched)
        self.validation_label.setText(
            "请妥善保管密码；软件不保存，也无法找回。" if valid and matched else
            "密码需为 12–128 位且不能全为空格" if not valid else "两次输入的密码不一致")

    def _pick_files(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "补充证据材料", "",
            "证据材料 (*.pdf *.docx *.xlsx *.png *.jpg *.jpeg *.webp *.gif *.bmp *.tif *.tiff *.txt *.md)")
        self.extra_files = list(dict.fromkeys(self.extra_files + paths))
        self.files_label.setText(f"已补选 {len(self.extra_files)} 个文件，标记为本次补充")
        self.files_label.setToolTip("\n".join(Path(path).name for path in self.extra_files))

    def _clear_files(self):
        self.extra_files.clear()
        self.files_label.setText("未补选材料")
        self.files_label.setToolTip("")


class CertificateMakerPage(BasePage):
    """内部认证证书生成器。"""

    def __init__(self, app):
        super().__init__(app)
        self._section = self._read_config()
        self._images: list[Path] = [
            Path(item) for item in self._section.get("images") or []
            if Path(str(item)).is_file()
        ]
        self._custom_out_dir = bool(self._section.get("out_dir"))
        self._out_dir = (Path(self._section["out_dir"]) if self._custom_out_dir
                         else export_output_dir("certificate", create=False))
        self._notes: list[str] = []
        self._usage_auto = True
        self._checkbox_widgets: dict[str, dict[str, QCheckBox | QRadioButton]] = {}
        self._checkbox_group_boxes: dict[str, QGroupBox] = {}
        self._matched_labels: dict[str, QLabel] = {}
        self._other_edits: dict[str, QLineEdit] = {}
        self._wm_edits: dict[str, QLineEdit] = {}
        self._cert_edits: dict[str, QLineEdit] = {}
        self._group_base_qss: dict[QGroupBox, str] = {}
        self._history_records: list[dict] = []
        self._history_selected_ids: set[str] = set()
        self._prefix_catalog = {key: [] for key in certificate_prefixes.SEGMENTS}
        self._prefix_error = ""
        try:
            self._prefix_catalog = certificate_prefixes.load_prefixes()
        except (OSError, ValueError):
            self._prefix_error = "前缀清单读取失败，已暂停管理。检查前缀配置后点刷新重试。"
        self._suspend_signals = False
        self._auto_end = True          # 授权截止是否仍在跟随「起始 +3 年」
        self._last_year: int | None = None   # 上次用于编号的年份（None=自动）
        self._auto_serial: int | None = None    # 「自动」时预留的下一个序号
        self._number_managed = True             # 当前编号是否按五段规则自动合成

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(180)
        self._preview_timer.timeout.connect(self._refresh_preview)

        self._preview_pages: list = []   # 最近一次渲染的两页，缩放时直接复用
        self._preview_zoom: str | float = "fit"
        self._preview_scaled_width: int | None = None
        self._preview_scale_timer = QTimer(self)
        self._preview_scale_timer.setSingleShot(True)
        self._preview_scale_timer.setInterval(120)
        self._preview_scale_timer.timeout.connect(self._scale_preview)

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(900)
        self._save_timer.timeout.connect(self._save_config)

        self._build_ui()
        self._restore_year(self._section.get("number_year"))
        self._restore_form(self._section.get("data") or {})
        self.auto_watermark_check.setChecked(
            bool(self._section.get("auto_watermark", True)))
        self._refresh_image_list()
        self._refresh_history()
        self._refresh_preview()
        self._maybe_auto_number()

    # ==================== 配置 ====================

    def _config_path(self) -> Path:
        return get_config_dir() / "config.json"

    def _read_config(self) -> dict:
        try:
            with open(self._config_path(), "r", encoding="utf-8") as handle:
                data = json.load(handle)
            section = data.get(_CONFIG_SECTION)
            return dict(section) if isinstance(section, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_config(self) -> None:
        data: dict = {}
        try:
            with open(self._config_path(), "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError):
            pass
        data[_CONFIG_SECTION] = {
            "data": self._collect_data().to_dict(),
            "images": [str(path) for path in self._images],
            "out_dir": str(self._out_dir) if self._custom_out_dir else "",
            "auto_watermark": self.auto_watermark_check.isChecked(),
            "number_year": self._selected_year() or 0,
        }
        try:
            with open(self._config_path(), "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, ensure_ascii=False)
        except OSError:
            pass

    def on_hide(self):
        self._save_config()

    def release_idle_memory(self):
        # 只释放两页渲染结果和缩放副本。输入、附件、缩放比例和历史记录原样保留。
        if (self.isVisible() or not self._preview_pages or not self.export_btn.isEnabled()
                or self._preview_timer.isActive() or self._preview_scale_timer.isActive()):
            return False
        for label in self.preview_labels:
            label.clear()
        self._preview_pages = []
        self._preview_scaled_width = None
        return True

    def on_show(self):
        if not self._custom_out_dir:
            try:
                self._out_dir = export_output_dir("certificate", create=False)
                self.dir_btn.setToolTip(str(self._out_dir))
            except OSError as exc:
                self.app.toast(str(exc), "error")
        self._reload_prefix_catalog()
        self._refresh_history()
        if hasattr(self, "_preview_timer"):
            self._refresh_preview()

    # ==================== 界面 ====================

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.source_label = QLabel("尚未导入协议文档 / 填写表")
        self.source_label.setStyleSheet("color: palette(placeholder-text); font-size: 12px;")
        self.source_label.setWordWrap(True)
        self.source_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(self.source_label, 1)
        self.import_btn = QPushButton("导入文档")
        self.import_btn.setToolTip(
            "支持 txt / md / docx / pdf 协议，或 xlsx 填写表（字段名称 + 填写内容）")
        self.import_btn.clicked.connect(self._on_import)
        toolbar.addWidget(self.import_btn)
        self.paste_btn = QPushButton("粘贴文本")
        self.paste_btn.clicked.connect(self._on_paste)
        toolbar.addWidget(self.paste_btn)
        self.number_btn = QPushButton("自动编号")
        self.number_btn.setToolTip("按所选年份已有证书的 6 位序号顺延，并自动计算校验码")
        self.number_btn.clicked.connect(self._on_auto_number)
        toolbar.addWidget(self.number_btn)
        self.more_btn = QPushButton("更多")
        self.more_btn.setProperty("menuButton", True)
        more_menu = QMenu(self.more_btn)
        more_menu.setToolTipsVisible(True)
        self.more_btn.setMenu(more_menu)
        self.dir_btn = more_menu.addAction("输出目录")
        self.dir_btn.setToolTip(str(self._out_dir))
        self.dir_btn.triggered.connect(self._on_pick_dir)
        self.word_btn = more_menu.addAction("导出 Word")
        self.word_btn.setToolTip(
            "导出「证书页 + 完整协议（正文 / 附件一 / 附件二）」的 .docx，"
            "正文按软件当前字段填充，冲突以软件为准")
        self.word_btn.triggered.connect(self._on_export_docx)
        self.sample_word_btn = more_menu.addAction("导出样本 Word")
        self.sample_word_btn.setToolTip(
            "无需填写字段，直接导出一份完整授权协议样本 .docx 到输出目录，"
            "全部为示意内容，可单独转发参考")
        self.sample_word_btn.triggered.connect(self._on_export_docx_sample)
        more_menu.addSeparator()
        self.clear_btn = more_menu.addAction("清空字段")
        self.clear_btn.setToolTip("清空表单全部已填内容，图片列表保留")
        self.clear_btn.triggered.connect(self._on_clear_fields)
        toolbar.addWidget(self.more_btn)
        self.export_btn = QPushButton("生成证书")
        self.export_btn.setProperty("variant", "primary")
        self.export_btn.setDefault(True)
        self.export_btn.clicked.connect(self._on_export)
        toolbar.addWidget(self.export_btn)
        root.addLayout(toolbar)

        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.addWidget(self._build_left_panel())
        self.splitter.addWidget(self._build_preview_panel())
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setHandleWidth(6)
        self.splitter.setSizes([440, 960])
        root.addWidget(self.splitter, 1)

    def _build_left_panel(self) -> QWidget:
        container = QWidget()
        container.setMinimumWidth(400)
        container.setMaximumWidth(580)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 8, 0)
        layout.setSpacing(8)

        self.left_tabs = QTabWidget()
        self.left_tabs.setObjectName("certificateEditorTabs")
        self.left_tabs.setStyleSheet(
            "QTabWidget#certificateEditorTabs::pane { border: 0; }"
            "QTabWidget#certificateEditorTabs > QTabBar::tab { background: transparent;"
            " border: 0; border-bottom: 2px solid transparent; padding: 6px 12px; }"
            "QTabWidget#certificateEditorTabs > QTabBar::tab:selected {"
            " color: palette(link); border-bottom-color: palette(highlight); }")
        self.left_tabs.addTab(self._scroll_page([
            self._build_source_card(),
            self._build_number_card(),
            self._build_work_card(),
            self._build_watermark_card(),
            self._build_cert_card(),
            self._build_period_card(),
            self._build_sign_card(),
            self._build_usage_card(),
        ]), "证书信息")
        self.left_tabs.addTab(self._scroll_page([self._build_check_card()]), "选项复核")
        self.left_tabs.addTab(self._build_image_tab(), "作品图片")
        self.left_tabs.addTab(self._build_history_tab(), "证书记录")
        self.left_tabs.addTab(self._build_prefix_tab(), "前缀管理")
        layout.addWidget(self.left_tabs, 1)
        return container

    @staticmethod
    def _scroll_page(widgets: list[QWidget]) -> QWidget:
        """把一组卡片放进可滚动容器。"""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 6, 0)
        body_layout.setSpacing(10)
        for widget in widgets:
            body_layout.addWidget(widget)
        body_layout.addStretch(1)
        scroll.setWidget(body)
        return scroll

    def _build_image_tab(self) -> QWidget:
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 8, 6, 0)
        layout.setSpacing(8)
        layout.addWidget(self._build_image_card())
        self.auto_watermark_check = QCheckBox("自动生成水印（导出时合成到作品图上）")
        self.auto_watermark_check.setToolTip(
            "按「选项复核 → 水印内容核对」的勾选项，把署名与认证号斜向平铺到作品图，\n"
            "并另存到输出目录的「水印件」文件夹。")
        self.auto_watermark_check.toggled.connect(self._on_field_changed)
        layout.addWidget(self.auto_watermark_check)
        layout.addWidget(_hint("图片按列表顺序排版：第 1 张放最大位，最多 6 张；"
                               "证书页不放图，全部在这里。"))
        layout.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(body)
        return scroll

    def _build_source_card(self) -> QWidget:
        frame, layout = _card("协议文档")
        self.source_file_label = QLabel("未导入")
        self.source_file_label.setStyleSheet("color: palette(window-text); font-size: 12px;")
        self.source_file_label.setWordWrap(True)
        layout.addWidget(self.source_file_label)
        self.notes_label = _hint("导入后显示解析提示；缺项在对应字段补齐即可。")
        layout.addWidget(self.notes_label)
        return frame

    def _build_number_card(self) -> QWidget:
        frame, layout = _card("证书编号")
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        self.number_edits: dict[str, QLineEdit] = {}

        # 第一段沿用历史选项，第二/三段以管理清单为唯一选项来源。
        self.prefix_combos: list[QComboBox] = []
        prefix_row = QHBoxLayout()
        prefix_row.setSpacing(3)
        prefix_pattern = QRegularExpression(r"[A-Za-z0-9]{1,8}")
        for index, default in enumerate(engine.ARCHIVE_PREFIX_PARTS):
            combo = QComboBox()
            combo.setEditable(True)
            combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            combo.setMaxVisibleItems(12)
            combo.setMinimumWidth(72)
            combo.setToolTip("编号第一段，可从历史值里选，也可直接输入" if index == 0 else
                             f"编号第 {index + 1} 段，可选项在「前缀管理」中增删改，也可临时输入")
            combo.lineEdit().setValidator(QRegularExpressionValidator(prefix_pattern, self))
            combo.lineEdit().setMaxLength(8)
            if index == 0:
                combo.addItem(default)
            else:
                combo.addItems(self._prefix_catalog[f"prefix{index + 1}"])
            combo.currentIndexChanged.connect(self._on_number_part_changed)
            combo.lineEdit().editingFinished.connect(self._on_number_part_changed)
            combo.lineEdit().textEdited.connect(self._on_number_part_changed)
            if index:
                prefix_row.addWidget(QLabel("-"))
            prefix_row.addWidget(combo, 1)
            self.prefix_combos.append(combo)
        grid.addWidget(QLabel("编号前缀"), 0, 0)
        grid.addLayout(prefix_row, 0, 1)

        # 年份：自动（本机）或手动指定
        self.year_combo = QComboBox()
        self.year_combo.setEditable(True)
        self.year_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.year_combo.setToolTip(
            "默认自动取本机当前年份；也可手动指定或直接输入年份（1900–2199），"
            "序号按该年份顺延")
        self.year_combo.addItem(f"自动（本机 {engine.default_year()}）", 0)
        for year in range(engine.YEAR_MIN, engine.YEAR_MAX + 1):
            self.year_combo.addItem(str(year), year)
        self.year_combo.lineEdit().setValidator(
            QIntValidator(engine.YEAR_MIN, engine.YEAR_MAX, self))
        self.year_combo.currentIndexChanged.connect(self._on_year_changed)
        self.year_combo.lineEdit().editingFinished.connect(self._on_year_changed)
        grid.addWidget(QLabel("编号年份"), 1, 0)
        grid.addWidget(self.year_combo, 1, 1)

        # 序号：自动下一个，或从该年已用序号里选 / 直接输入
        self.serial_combo = QComboBox()
        self.serial_combo.setEditable(True)
        self.serial_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.serial_combo.setMaxVisibleItems(14)
        self.serial_combo.setToolTip("默认自动顺延；也可选该年已用序号或直接输入 6 位序号")
        self.serial_combo.addItem("自动（下一个）", 0)
        self.serial_combo.lineEdit().setValidator(QIntValidator(1, 999999, self))
        self.serial_combo.lineEdit().setMaxLength(6)
        self.serial_combo.currentIndexChanged.connect(self._on_number_part_changed)
        self.serial_combo.lineEdit().editingFinished.connect(self._on_number_part_changed)
        self.serial_combo.lineEdit().textEdited.connect(self._on_number_part_changed)
        grid.addWidget(QLabel("证书序号"), 2, 0)
        grid.addWidget(self.serial_combo, 2, 1)

        # 五段合成后的完整编号（只读预览，含校验码）
        grid.addWidget(_field_label("内部认证号", "archive_no"), 3, 0, 1, 2)
        edit = QLineEdit()
        edit.setReadOnly(True)
        edit.setPlaceholderText("FMJJ-DB-ART-年份-6位序号-8位校验码")
        number_font = QFont(edit.font())
        number_font.setFamilies(["Consolas", "Courier New"])
        edit.setFont(number_font)
        self.number_edits["archive_no"] = edit
        grid.addWidget(edit, 4, 0, 1, 2)
        layout.addLayout(grid)
        layout.addWidget(_hint(
            "第二、三段可选项在「前缀管理」中增删改；三个前缀仍可临时输入。"
            "年份默认本机也可手选，序号自动顺延或手填；"
            "下方编号由五段 + 校验码自动合成。"))
        return frame

    def _build_prefix_tab(self) -> QWidget:
        self.prefix_lists: dict[str, QListWidget] = {}
        self.prefix_inputs: dict[str, QLineEdit] = {}
        self.prefix_add_buttons: dict[str, QPushButton] = {}
        self.prefix_update_buttons: dict[str, QPushButton] = {}
        self.prefix_delete_buttons: dict[str, QPushButton] = {}
        self.prefix_clear_buttons: dict[str, QPushButton] = {}
        cards = []
        for segment, title in (("prefix2", "第二段前缀"), ("prefix3", "第三段前缀")):
            frame, layout = _card(title)
            listing = _PrefixListWidget()
            listing.setMinimumHeight(100)
            listing.setMaximumHeight(100)
            listing.setToolTip("选择后可修改或删除；再次点击、点击空白处或按 Esc 取消选择")
            listing.itemSelectionChanged.connect(
                lambda key=segment: self._on_prefix_selected(key))
            self.prefix_lists[segment] = listing
            layout.addWidget(listing)
            row = QHBoxLayout()
            row.setSpacing(6)
            row.addWidget(QLabel("前缀值"))
            editor = QLineEdit()
            editor.setMaxLength(8)
            editor.setPlaceholderText("1–8 位英文字母或数字")
            editor.setValidator(QRegularExpressionValidator(
                QRegularExpression(r"[A-Za-z0-9]{1,8}"), self))
            editor.textChanged.connect(lambda _text, key=segment: self._update_prefix_actions(key))
            self.prefix_inputs[segment] = editor
            row.addWidget(editor, 1)
            layout.addLayout(row)
            actions = QHBoxLayout()
            actions.setSpacing(8)
            delete_btn = QPushButton("删除")
            delete_btn.setProperty("variant", "danger")
            delete_btn.setToolTip("从可选清单删除；当前表单和已签发证书编号保持不变")
            delete_btn.clicked.connect(lambda _checked=False, key=segment: self._on_prefix_delete(key))
            self.prefix_delete_buttons[segment] = delete_btn
            actions.addWidget(delete_btn)
            actions.addStretch(1)
            clear_btn = QPushButton("取消选择")
            clear_btn.setToolTip("取消当前条目并清空输入，不修改前缀清单")
            clear_btn.clicked.connect(listing.clear_current_selection)
            self.prefix_clear_buttons[segment] = clear_btn
            actions.addWidget(clear_btn)
            update_btn = QPushButton("修改")
            update_btn.setToolTip("选中条目并输入新值后保存修改")
            update_btn.clicked.connect(lambda _checked=False, key=segment: self._on_prefix_update(key))
            self.prefix_update_buttons[segment] = update_btn
            actions.addWidget(update_btn)
            add_btn = QPushButton("新增")
            add_btn.setToolTip("将输入值保存到该段可选清单，英文字母自动转大写")
            add_btn.clicked.connect(lambda _checked=False, key=segment: self._on_prefix_add(key))
            self.prefix_add_buttons[segment] = add_btn
            actions.addWidget(add_btn)
            layout.addLayout(actions)
            cards.append(frame)
        footer = QWidget()
        footer_layout = QVBoxLayout(footer)
        footer_layout.setContentsMargins(0, 0, 0, 0)
        self.prefix_status = _hint("")
        footer_layout.addWidget(self.prefix_status)
        refresh = QPushButton("刷新清单")
        refresh.clicked.connect(lambda: self._reload_prefix_catalog(notify=True))
        footer_layout.addWidget(refresh, 0, Qt.AlignmentFlag.AlignRight)
        cards.append(footer)
        self._refresh_prefix_lists()
        return self._scroll_page(cards)

    def _selected_prefix(self, segment: str) -> str | None:
        selected = self.prefix_lists[segment].selectedItems()
        item = selected[0] if selected else None
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _on_prefix_selected(self, segment: str) -> None:
        self.prefix_inputs[segment].setText(self._selected_prefix(segment) or "")
        self._update_prefix_actions(segment)

    def _update_prefix_actions(self, segment: str) -> None:
        selected = self._selected_prefix(segment)
        try:
            value = certificate_prefixes.normalize_prefix(self.prefix_inputs[segment].text())
        except ValueError:
            value = ""
        values = self._prefix_catalog[segment]
        available = not self._prefix_error
        self.prefix_inputs[segment].setEnabled(available)
        self.prefix_add_buttons[segment].setEnabled(
            available and bool(value) and value not in values
            and len(values) < certificate_prefixes.MAX_ENTRIES)
        self.prefix_update_buttons[segment].setEnabled(
            available and bool(selected) and bool(value) and value not in values)
        self.prefix_delete_buttons[segment].setEnabled(available and bool(selected))
        self.prefix_clear_buttons[segment].setEnabled(bool(selected))

    def _refresh_prefix_lists(self, selected: tuple[str, str] | None = None) -> None:
        for segment, listing in self.prefix_lists.items():
            current = selected[1] if selected and selected[0] == segment else self._selected_prefix(segment)
            blocked = listing.blockSignals(True)
            try:
                listing.clear()
                for value in self._prefix_catalog[segment]:
                    item = QListWidgetItem(value)
                    item.setData(Qt.ItemDataRole.UserRole, value)
                    listing.addItem(item)
                    if value == current:
                        listing.setCurrentItem(item)
                if not listing.count():
                    item = QListWidgetItem("暂无前缀，输入后点新增")
                    item.setFlags(Qt.ItemFlag.NoItemFlags)
                    listing.addItem(item)
            finally:
                listing.blockSignals(blocked)
            self._on_prefix_selected(segment)
        self.prefix_status.setText(self._prefix_error or
            "清单自动保存，仅管理第二、三段的可选项；修改或删除不改动当前表单和已签发证书。")

    def _reload_prefix_catalog(self, *, notify: bool = False) -> None:
        try:
            catalog = certificate_prefixes.load_prefixes()
        except (OSError, ValueError):
            self._prefix_error = "前缀清单读取失败，已暂停管理。检查前缀配置后点刷新重试。"
        else:
            self._prefix_catalog = catalog
            self._prefix_error = ""
            self._refresh_prefix_options()
        self._refresh_prefix_lists()
        if notify:
            self.app.toast("前缀清单读取失败，请检查配置后重试" if self._prefix_error else "已刷新前缀清单",
                           "error" if self._prefix_error else "success")

    def _save_prefix_change(self, action: str, segment: str) -> None:
        value = self.prefix_inputs[segment].text()
        try:
            if action == "add":
                catalog = certificate_prefixes.add_prefix(segment, value)
            elif action == "update":
                catalog = certificate_prefixes.update_prefix(segment, self._selected_prefix(segment), value)
            else:
                value = self._selected_prefix(segment)
                catalog = certificate_prefixes.delete_prefix(segment, value)
        except ValueError as exc:
            self.app.toast(str(exc), "warning")
            return
        except OSError:
            self.app.toast("前缀保存失败，请检查配置目录是否可写后重试", "error")
            return
        self._prefix_catalog = catalog
        self._prefix_error = ""
        self._refresh_prefix_options()
        chosen = certificate_prefixes.normalize_prefix(value) if action != "delete" else ""
        self._refresh_prefix_lists((segment, chosen))
        self.app.toast({"add": "已新增前缀", "update": "已修改前缀", "delete": "已删除前缀"}[action], "success")

    def _on_prefix_add(self, segment: str) -> None:
        self._save_prefix_change("add", segment)

    def _on_prefix_update(self, segment: str) -> None:
        self._save_prefix_change("update", segment)

    def _on_prefix_delete(self, segment: str) -> None:
        value = self._selected_prefix(segment)
        if not value:
            return
        box = QMessageBox(self)
        box.setWindowTitle("删除前缀")
        box.setText(f"从第{'二' if segment == 'prefix2' else '三'}段可选清单中删除「{value}」？")
        box.setInformativeText("当前表单和已签发证书的编号保持不变。")
        box.addButton("删除", QMessageBox.ButtonRole.DestructiveRole)
        cancel_btn = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel_btn)
        box.setEscapeButton(cancel_btn)
        box.exec()
        clicked = box.clickedButton()
        if clicked is not None and box.buttonRole(clicked) == QMessageBox.ButtonRole.DestructiveRole:
            self._save_prefix_change("delete", segment)

    def _build_work_card(self) -> QWidget:
        frame, layout = _card("作品与署名")
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        self.text_edits: dict[str, QLineEdit] = {}
        for row, (key, label, placeholder) in enumerate(_TEXT_FIELDS):
            grid.addWidget(_field_label(label, key), row, 0)
            edit = QLineEdit()
            edit.setPlaceholderText(placeholder)
            edit.textChanged.connect(self._on_field_changed)
            self.text_edits[key] = edit
            grid.addWidget(edit, row, 1)
        layout.addLayout(grid)
        return frame

    def _build_watermark_card(self) -> QWidget:
        frame, layout = _card("附件一 · 图片内署名（自动水印）")
        layout.addWidget(_hint("留空自动跟随正文；哪些内容进图片水印，由「选项复核」里"
                               "「水印内容核对」的勾选决定。"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        for row, (key, label, placeholder) in enumerate(_WM_FIELDS):
            grid.addWidget(_field_label(label, key), row, 0)
            edit = QLineEdit()
            edit.setPlaceholderText(placeholder)
            edit.textChanged.connect(self._on_field_changed)
            self._wm_edits[key] = edit
            grid.addWidget(edit, row, 1)
        layout.addLayout(grid)
        return frame

    def _build_cert_card(self) -> QWidget:
        frame, layout = _card("证书载明（留空自动跟随）")
        layout.addWidget(_hint("证书页优先用这里的值；留空则跟随协议正文 / 附件一。"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        for row, (key, label, placeholder) in enumerate(_CERT_FIELDS):
            grid.addWidget(_field_label(label, key), row, 0)
            edit = QLineEdit()
            edit.setPlaceholderText(placeholder)
            edit.textChanged.connect(self._on_field_changed)
            self._cert_edits[key] = edit
            grid.addWidget(edit, row, 1)
        layout.addLayout(grid)
        return frame

    def _build_period_card(self) -> QWidget:
        frame, layout = _card("授权期限")
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        self.date_edits: dict[str, DateField] = {}
        for row, (key, label, placeholder) in enumerate(_DATE_FIELDS):
            grid.addWidget(_field_label(label, key), row, 0)
            edit = DateField()
            edit.setToolTip(placeholder)
            if key == "renew_until":
                edit.setEnabled(False)
            edit.dateChanged.connect(self._on_field_changed)
            edit.dateChanged.connect(
                lambda _d, k=key: self._on_date_changed(k))
            self.date_edits[key] = edit
            grid.addWidget(edit, row, 1)
        layout.addLayout(grid)
        hint = _hint("点输入框右侧箭头用日历选择；授权截止默认按起始日 +3 年，可手动改。"
                     "留空时证书显示「自双方确认之日起，按协议第四条执行」。")
        layout.addWidget(hint)
        return frame

    def _build_sign_card(self) -> QWidget:
        frame, layout = _card("签发")
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        self.sign_edits: dict[str, QLineEdit] = {}
        for row, (key, label, placeholder) in enumerate(_SIGN_FIELDS):
            grid.addWidget(_field_label(label, key), row, 0)
            edit = QLineEdit()
            edit.setPlaceholderText(placeholder)
            edit.textChanged.connect(self._on_field_changed)
            self.sign_edits[key] = edit
            grid.addWidget(edit, row, 1)
        layout.addLayout(grid)
        return frame

    def _build_usage_card(self) -> QWidget:
        frame, layout = _card("授权用途摘要")
        self.usage_edit = QPlainTextEdit()
        self.usage_edit.setPlaceholderText("勾选作品类型后自动匹配；手动修改后不再自动覆盖。")
        self.usage_edit.setFixedHeight(76)
        self.usage_edit.textChanged.connect(self._on_usage_edited)
        layout.addWidget(self.usage_edit)
        row = QHBoxLayout()
        row.addWidget(_hint("证书第 12 项载明内容"))
        row.addStretch(1)
        self.usage_reset_btn = QPushButton("按类型恢复")
        self.usage_reset_btn.clicked.connect(self._on_usage_reset)
        row.addWidget(self.usage_reset_btn)
        layout.addLayout(row)
        return frame

    def _build_check_card(self) -> QWidget:
        frame, layout = _card("复选框复核（对应协议中的 □）")
        layout.addWidget(_hint("自动带出文档里的勾选；核对后可直接改，改完即生效。"))

        for group in engine.CHECK_GROUPS:
            box = QGroupBox(group["label"])
            box.setStyleSheet(
                "QGroupBox { border: 1px solid palette(midlight); border-radius: 6px;"
                " margin-top: 10px; padding-top: 6px; }"
                "QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }"
            )
            box_layout = QVBoxLayout(box)
            box_layout.setContentsMargins(10, 8, 10, 10)
            box_layout.setSpacing(6)
            self._group_base_qss[box] = box.styleSheet()
            head = QHBoxLayout()
            if group["key"] in _GROUP_REQUIRED_KEYS:
                star = QLabel("*")
                star.setStyleSheet(f"color: {_danger()}; font-weight: bold;")
                star.setToolTip("必填项")
                head.addWidget(star)
            matched = QLabel("未匹配")
            matched.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
            head.addWidget(matched)
            head.addStretch(1)
            box_layout.addLayout(head)

            widgets: dict[str, QCheckBox | QRadioButton] = {}
            if group["key"] == "watermark_items":
                for item in group["items"]:
                    check = QCheckBox(item)
                    check.setToolTip("勾选后，该内容会合成进作品图水印")
                    check.toggled.connect(self._on_check_toggled)
                    widgets[item] = check
                    box_layout.addWidget(check)
            else:
                cols = 2 if len(group["items"]) > 2 else len(group["items"])
                grid = QGridLayout()
                grid.setHorizontalSpacing(10)
                grid.setVerticalSpacing(4)
                for index, item in enumerate(group["items"]):
                    if group["single"]:
                        widget = QRadioButton(item)
                        widget.setAutoExclusive(False)  # 互斥由代码保证，允许全部取消
                    else:
                        widget = QCheckBox(item)
                    widget.toggled.connect(self._on_check_toggled)
                    widgets[item] = widget
                    grid.addWidget(widget, index // cols, index % cols)
                box_layout.addLayout(grid)
                other_spec = _OTHER_EDITS.get(group["key"])
                if other_spec:
                    field_key, label, placeholder = other_spec
                    other_row = QHBoxLayout()
                    other_row.addWidget(_field_label(label, field_key))
                    edit = QLineEdit()
                    edit.setPlaceholderText(placeholder)
                    edit.setEnabled(False)
                    edit.textChanged.connect(self._on_field_changed)
                    self._other_edits[field_key] = edit
                    other_row.addWidget(edit, 1)
                    box_layout.addLayout(other_row)
                    if group["key"] == "art_type":
                        self.art_type_other = edit

            self._checkbox_widgets[group["key"]] = widgets
            self._checkbox_group_boxes[group["key"]] = box
            self._matched_labels[group["key"]] = matched
            layout.addWidget(box)
        return frame

    def _build_image_card(self) -> QWidget:
        frame, layout = _card("图片（第 2 页）")
        layout.addWidget(_hint("作品图 / 水印样本，最多 6 张；完整显示不裁切。"))
        self.image_list = QListWidget()
        self.image_list.setFixedHeight(120)
        self.image_list.setSelectionMode(QListWidget.ExtendedSelection)
        layout.addWidget(self.image_list)
        row = QHBoxLayout()
        add_btn = QPushButton("添加图片")
        add_btn.clicked.connect(self._on_add_images)
        row.addWidget(add_btn)
        up_btn = QPushButton("上移")
        up_btn.clicked.connect(lambda: self._move_image(-1))
        row.addWidget(up_btn)
        down_btn = QPushButton("下移")
        down_btn.clicked.connect(lambda: self._move_image(1))
        row.addWidget(down_btn)
        remove_btn = QPushButton("移除")
        remove_btn.clicked.connect(self._on_remove_images)
        row.addWidget(remove_btn)
        clear_btn = QPushButton("清空")
        clear_btn.clicked.connect(self._on_clear_images)
        row.addWidget(clear_btn)
        row.addStretch(1)
        layout.addLayout(row)
        return frame

    def _build_history_tab(self) -> QWidget:
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 8, 6, 0)
        layout.setSpacing(8)
        self.history_search = QLineEdit()
        self.history_search.setPlaceholderText("按作品 / 认证号 / 圈名筛选")
        self.history_search.setClearButtonEnabled(True)
        self.history_search.textChanged.connect(self._filter_history)
        layout.addWidget(self.history_search)
        self.history_list = QListWidget()
        self.history_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.history_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.history_list.setToolTip("勾选记录用于加密导出；载入和删除只作用于当前行")
        self.history_list.itemChanged.connect(self._on_history_check_changed)
        self.history_list.itemDoubleClicked.connect(lambda _item: self._on_history_load())
        self.history_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.history_list.customContextMenuRequested.connect(self._on_history_menu)
        layout.addWidget(self.history_list, 1)
        selection_row = QHBoxLayout()
        self.history_select_all_btn = QPushButton("全选结果")
        self.history_select_all_btn.setToolTip("勾选当前筛选结果，保留筛选外已勾选的记录")
        self.history_select_all_btn.clicked.connect(self._select_visible_history)
        selection_row.addWidget(self.history_select_all_btn)
        self.history_clear_selection_btn = QPushButton("取消选择")
        self.history_clear_selection_btn.setToolTip("取消所有勾选，包含筛选外的记录")
        self.history_clear_selection_btn.clicked.connect(self._clear_history_selection)
        selection_row.addWidget(self.history_clear_selection_btn)
        self.history_selection_label = _hint("已勾选 0 条")
        selection_row.addWidget(self.history_selection_label, 1)
        layout.addLayout(selection_row)
        row = QHBoxLayout()
        load_btn = QPushButton("载入")
        load_btn.setToolTip("把历史记录回填到表单（只含数据，不含图片）")
        load_btn.clicked.connect(self._on_history_load)
        row.addWidget(load_btn)
        delete_btn = QPushButton("删除")
        delete_btn.setToolTip("只删除当前行，不按勾选批量删除")
        delete_btn.clicked.connect(self._on_history_delete)
        row.addWidget(delete_btn)
        clear_btn = QPushButton("清空")
        clear_btn.clicked.connect(self._on_history_clear)
        row.addWidget(clear_btn)
        self._history_mutation_buttons = (load_btn, delete_btn, clear_btn)
        row.addStretch(1)
        self.history_export_btn = QPushButton("加密导出")
        self.history_export_btn.setProperty("variant", "primary")
        self.history_export_btn.setToolTip("将勾选的证书记录与可用材料合并导出为一个密码加密 ZIP")
        self.history_export_btn.setEnabled(False)
        self.history_export_btn.clicked.connect(self._on_history_export)
        row.addWidget(self.history_export_btn)
        layout.addLayout(row)
        self.evidence_progress = QProgressBar()
        self.evidence_progress.setRange(0, 100)
        self.evidence_progress.hide()
        layout.addWidget(self.evidence_progress)
        layout.addWidget(_hint("历史只保存字段数据，不保存图片；同一认证号重复生成会合并为一条。"
                               "加密导出可包含已关联产物或本次补充材料；旧记录可能仅含字段。"
                               "右键记录可删除，并选择保留或作废该序号。"))
        return body

    def _build_preview_panel(self) -> QWidget:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.preview_status = QLabel("")
        self.preview_status.setWordWrap(True)
        self.preview_status.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        layout.addWidget(self.preview_status)

        scale_row = QHBoxLayout()
        scale_row.setSpacing(6)
        scale_row.addWidget(QLabel("预览缩放"))
        self.preview_scale = QComboBox()
        self.preview_scale.setEditable(True)
        self.preview_scale.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.preview_scale.setMinimumContentsLength(7)
        self.preview_scale.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.preview_scale.setMinimumWidth(112)
        self.preview_scale.lineEdit().setMaxLength(16)
        self.preview_scale.lineEdit().installEventFilter(self)
        for text, value in (("适配宽度", "fit"), ("25%", 0.25), ("50%", 0.5),
                            ("75%", 0.75), ("100%", 1.0), ("125%", 1.25),
                            ("150%", 1.5), ("200%", 2.0)):
            self.preview_scale.addItem(text, value)
        self.preview_scale.setToolTip(
            "选择预设，或输入 10–200%（如 37.5%）后按 Enter；100% 对应 1700 像素宽")
        self.preview_scale.activated.connect(self._on_preview_scale_selected)
        self.preview_scale.lineEdit().editingFinished.connect(self._commit_preview_scale)
        scale_row.addWidget(self.preview_scale)
        self.preview_fit_btn = QPushButton("适配宽度")
        self.preview_fit_btn.setToolTip("按右侧可用宽度完整显示页面，拖动分隔条时自动跟随")
        self.preview_fit_btn.clicked.connect(lambda: self._set_preview_zoom("fit"))
        scale_row.addWidget(self.preview_fit_btn)
        self.preview_scale_actual = QLabel("")
        self.preview_scale_actual.setStyleSheet(
            "color: palette(placeholder-text); font-size: 11px;")
        scale_row.addWidget(self.preview_scale_actual)
        scale_row.addStretch(1)
        layout.addLayout(scale_row)

        scroll = QScrollArea()
        self._preview_scroll = scroll
        scroll.setWidgetResizable(True)
        # 保留滚动条位置，避免两页总高临界时显隐改变宽度、反复触发适配。
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        scroll.viewport().installEventFilter(self)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(8, 8, 8, 8)
        body_layout.setSpacing(12)
        self.preview_labels: list[QLabel] = []
        for _ in range(2):
            label = QLabel()
            label.setAlignment(Qt.AlignCenter)
            label.setStyleSheet(
                "background: palette(alternate-base); border: 1px solid palette(shadow);"
                " border-radius: 6px; color: palette(placeholder-text); font-size: 12px;"
            )
            label.setMinimumHeight(300)
            body_layout.addWidget(label, 0, Qt.AlignmentFlag.AlignHCenter)
            self.preview_labels.append(label)
        body_layout.addStretch(1)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)
        return container

    # ==================== 表单读写 ====================

    def _collect_data(self) -> engine.CertificateData:
        data = engine.CertificateData()
        for key, edit in {**self.number_edits, **self.text_edits, **self._wm_edits,
                          **self._cert_edits, **self.date_edits, **self.sign_edits}.items():
            setattr(data, key, edit.text().strip())
        for group in engine.CHECK_GROUPS:
            key = group["key"]
            widgets = self._checkbox_widgets.get(key, {})
            selected = [item for item, widget in widgets.items() if widget.isChecked()]
            value = (selected or [""])[0]
            if key == "art_type":
                data.art_type = value
            elif key == "cert_status":
                data.status = value or "有效"
            elif key == "sample_format":
                data.sample_format = value
            elif key == "image_format":
                data.image_format = value
            elif key == "watermark_items":
                data.watermark_items = selected
            elif key == "usage_places":
                data.usage_places = selected
        check_values: dict[str, str] = {}
        for group_key, spec in _OTHER_EDITS.items():
            field_key = spec[0]
            text = self._other_edits[field_key].text().strip()
            setattr(data, field_key, text)
            if text:
                check_values[f"{group_key}.其他"] = text
        check_values.update({
            f"watermark_items.{item}": getattr(data, field, "")
            for item, field in _WM_CHECK_FIELDS.items() if getattr(data, field, "")
        })
        data.check_values = check_values
        data.auto_watermark = self.auto_watermark_check.isChecked()
        if not self._usage_auto:
            data.usage_note = self.usage_edit.toPlainText().strip()
        return data

    def _restore_form(self, payload: dict) -> None:
        data = engine.CertificateData.from_dict(payload)
        previous = self._suspend_signals
        self._suspend_signals = True
        try:
            for key, edit in {**self.number_edits, **self.text_edits, **self._wm_edits,
                              **self._cert_edits, **self.date_edits,
                              **self.sign_edits}.items():
                edit.setText(getattr(data, key, ""))
            for group in engine.CHECK_GROUPS:
                widgets = self._checkbox_widgets.get(group["key"], {})
                selected = {
                    "art_type": data.art_type,
                    "cert_status": data.status,
                    "sample_format": data.sample_format,
                    "image_format": data.image_format,
                }.get(group["key"])
                for item, widget in widgets.items():
                    if group["key"] == "watermark_items":
                        widget.setChecked(item in data.watermark_items)
                    elif group["key"] == "usage_places":
                        widget.setChecked(item in data.usage_places)
                    else:
                        widget.setChecked(item == selected)
            for group_key, spec in _OTHER_EDITS.items():
                field_key = spec[0]
                self._other_edits[field_key].setText(getattr(data, field_key, ""))
            self._usage_auto = not bool(payload.get("usage_note"))
            self.usage_edit.setPlainText(data.usage_note)
            self._sync_other_edits()
            self.date_edits["renew_until"].setEnabled(data.status == "已续签")
            start = self.date_edits["period_start"].text()
            end = self.date_edits["period_end"].text()
            expected = ""
            parsed = QDate.fromString(start, "yyyy-MM-dd") if start else QDate()
            if parsed.isValid():
                expected = parsed.addYears(3).toString("yyyy-MM-dd")
            self._auto_end = not end or end == expected
            self._sync_number_controls(self.number_edits["archive_no"].text())
        finally:
            self._suspend_signals = previous

    def _sync_other_edits(self) -> None:
        """「其他」说明输入框只在对应项被勾选时可用。"""
        for group_key, spec in _OTHER_EDITS.items():
            field_key = spec[0]
            edit = self._other_edits.get(field_key)
            if edit is None:
                continue
            group = engine.CHECK_GROUP_BY_KEY.get(group_key) or {}
            widgets = self._checkbox_widgets.get(group_key, {})
            checked = any(widget.isChecked() for item, widget in widgets.items() if item == "其他")
            if not checked and group.get("single"):
                checked = self._selected(group_key) == "其他"
            edit.setEnabled(checked)

    # ==================== 必填校验 ====================

    def _required_widgets(self) -> dict[str, QWidget]:
        """必填字段 → 对应控件（用于加红框）。"""
        widgets: dict[str, QWidget] = {}
        for key in _REQUIRED_KEYS:
            for table in (self.number_edits, self.text_edits, self._wm_edits,
                          self._cert_edits, self.date_edits, self.sign_edits):
                if key in table:
                    widgets[key] = table[key]
                    break
        for key, group_key in (("art_type", "art_type"),
                               ("sample_format", "sample_format"),
                               ("image_format", "image_format")):
            box = self._checkbox_group_boxes.get(group_key)
            if box is not None:
                widgets[key] = box
        if "renew_until" in self.date_edits:
            widgets["renew_until"] = self.date_edits["renew_until"]
        widgets["art_type_other"] = self.art_type_other
        return widgets

    def _set_invalid(self, widget: QWidget, invalid: bool) -> None:
        if isinstance(widget, QGroupBox):
            base = self._group_base_qss.get(widget, "")
            widget.setStyleSheet(
                base + (f"\nQGroupBox {{ border: 2px solid {_danger()}; }}" if invalid else ""))
        else:
            widget.setStyleSheet(_invalid_qss() if invalid else "")

    def _validate_required(self) -> list[str]:
        """按必填清单给未填字段加红框，返回缺失项中文名。"""
        missing = engine.required_missing(self._collect_data())
        keys = {key for key, _label in missing}
        for key, widget in self._required_widgets().items():
            self._set_invalid(widget, key in keys)
        return [label for _key, label in missing]

    def _confirm_required(self, data: engine.CertificateData) -> bool:
        """必填项缺失时弹确认；确认后仍允许生成（红框已标出）。"""
        missing = engine.required_missing(data)
        self._validate_required()
        if not missing:
            return True
        names = "\n".join(f"· {label}" for _key, label in missing[:12])
        if len(missing) > 12:
            names += f"\n… 共 {len(missing)} 项"
        return QMessageBox.question(
            self, "必填项未填",
            f"还有 {len(missing)} 项必填未填（已标红）：\n\n{names}\n\n仍要继续吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) == QMessageBox.Yes

    def _restore_matched_marks(self, checks: dict) -> None:
        for group in engine.CHECK_GROUPS:
            key = group["key"]
            matched = list(checks.get(key) or [])
            if group["single"]:
                matched = matched[:1]
            widgets = self._checkbox_widgets.get(key, {})
            for item, widget in widgets.items():
                hit = item in matched
                widget.setText(f"{item}（已匹配）" if hit else item)
                widget.setToolTip("文档中已勾选，请复核" if hit else "")
                if hit:
                    widget.setChecked(True)
            label = self._matched_labels.get(key)
            if label is not None:
                label.setText(f"自动匹配 {len(matched)}/{len(group['items'])} 项"
                              if matched else "文档中未匹配到勾选")
        self._sync_other_edits()
        self.date_edits["renew_until"].setEnabled(self._selected("cert_status") == "已续签")
        matched_groups = sum(1 for group in engine.CHECK_GROUPS if checks.get(group["key"]))
        self.left_tabs.setTabText(
            1, f"选项复核 {matched_groups}/{len(engine.CHECK_GROUPS)}")

    def _apply_parse(self, result: engine.ParseResult) -> None:
        self._suspend_signals = True
        try:
            self._restore_form(result.fields.to_dict())
            self._restore_matched_marks(result.checks)
            if result.fields.art_type:
                self._apply_type_usage(result.fields.art_type)
        finally:
            self._suspend_signals = False
        self._maybe_auto_number()
        self._notes = list(result.notes)
        self.source_file_label.setText(result.source or "已导入")
        self.source_label.setText(f"解析完成 · {result.matched_summary()}")
        self._refresh_notes()
        self._refresh_preview()

    def _refresh_notes(self) -> None:
        data = self._collect_data()
        required = [label for _key, label in engine.required_missing(data)]
        if required:
            text = f"必填未填 {len(required)} 项：" + "、".join(required[:6])
            if len(required) > 6:
                text += "…"
            self.notes_label.setStyleSheet(f"color: {_danger()}; font-size: 11px;")
            self.notes_label.setText(text)
            return
        lines = list(self._notes) or []
        if not lines:
            self.notes_label.setText("字段齐全，可直接生成")
            self.notes_label.setStyleSheet("color: palette(link); font-size: 11px;")
            return
        self.notes_label.setStyleSheet("color: palette(placeholder-text); font-size: 11px;")
        self.notes_label.setText("\n".join(f"· {line}" for line in lines))

    # ==================== 交互 ====================

    def _on_date_changed(self, key: str) -> None:
        """授权起始变动时，截止默认跟随「+3 年」；手动改截止后不再跟随。"""
        if self._suspend_signals:
            return
        if key == "period_end":
            self._auto_end = False
            return
        if key != "period_start":
            return
        start = self.date_edits["period_start"].text()
        end_field = self.date_edits["period_end"]
        if not start:
            return
        if end_field.text() and not self._auto_end:
            return
        parsed = QDate.fromString(start, "yyyy-MM-dd")
        if not parsed.isValid():
            return
        previous = self._suspend_signals
        self._suspend_signals = True
        try:
            end_field.setText(parsed.addYears(3).toString("yyyy-MM-dd"))
        finally:
            self._suspend_signals = previous
        self._auto_end = True
        self._on_field_changed()

    def _maybe_auto_number(self) -> None:
        """编号为空时自动补一个；已有编号则把五段拆回各控件。"""
        edit = self.number_edits.get("archive_no")
        if edit is None:
            return
        self._refresh_auto_serial()
        current = edit.text().strip()
        if not current:
            self._apply_auto_number()
            return
        self._sync_number_controls(current)
        self._compose_into_preview()

    # ---------- 五段编号：前缀 / 年份 / 序号 ----------

    def _selected_year(self) -> int | None:
        """编号年份：返回具体年份；自动或无效输入返回 None（本机当前年份）。"""
        text = self.year_combo.currentText().strip()
        if text.isdigit():
            year = int(text)
            if engine.YEAR_MIN <= year <= engine.YEAR_MAX:
                return year
        return None

    def _selected_serial(self) -> int | None:
        """当前序号：手填/选中的具体序号，或在「自动」时取预留的下一个。"""
        text = self.serial_combo.currentText().strip()
        if text.isdigit():
            serial = int(text)
            return serial if 1 <= serial <= 999999 else None
        return self._auto_serial

    def _prefix_values(self) -> list[str]:
        return [combo.currentText().strip().upper() for combo in self.prefix_combos]

    def _restore_year(self, value) -> None:
        try:
            year = int(value or 0)
        except (TypeError, ValueError):
            year = 0
        self.year_combo.blockSignals(True)
        try:
            index = self.year_combo.findData(year)
            if index >= 0:
                self.year_combo.setCurrentIndex(index)
            elif engine.YEAR_MIN <= year <= engine.YEAR_MAX:
                self.year_combo.setEditText(str(year))
        finally:
            self.year_combo.blockSignals(False)
        self._last_year = self._selected_year()

    @staticmethod
    def _set_combo_text(combo: QComboBox, text: str) -> None:
        index = combo.findText(text)
        if index >= 0:
            combo.setCurrentIndex(index)
        else:
            combo.setEditText(text)

    def _refresh_auto_serial(self) -> None:
        """按所选年份与已有编号算出「下一个序号」（含保留/作废的序号）。"""
        self._auto_serial = engine.next_serial(
            self._selected_year(), self._existing_codes())
        if getattr(self, "serial_combo", None) and self.serial_combo.count():
            label = ("自动（下一个）" if not self._auto_serial
                     else f"自动（下一个：{self._auto_serial:0{engine.ARCHIVE_SERIAL_DIGITS}d}）")
            self.serial_combo.setItemText(0, label)

    def _rebuild_serial_choices(self) -> None:
        """序号下拉列出该年份已用序号，保留当前选择/输入。"""
        year = self._selected_year() or engine.default_year()
        used = sorted({
            serial for found_year, serial in
            (engine.archive_parts(code) for code in self._existing_codes())
            if found_year == year and serial
        })
        try:
            retired = certificate_history.retired_serials(year)
        except OSError:
            retired = set()
        # 已保留 / 已作废的序号不再作为可选项，但仍参与自动顺延
        used = [serial for serial in used if serial not in retired]
        current = self.serial_combo.currentText().strip()
        previous = self._suspend_signals
        self._suspend_signals = True
        try:
            self.serial_combo.clear()
            auto_label = ("自动（下一个）" if not self._auto_serial
                          else f"自动（下一个：{self._auto_serial:0{engine.ARCHIVE_SERIAL_DIGITS}d}）")
            self.serial_combo.addItem(auto_label, 0)
            for serial in used:
                self.serial_combo.addItem(f"{serial:0{engine.ARCHIVE_SERIAL_DIGITS}d}", serial)
            if current and current.isdigit():
                self._set_combo_text(self.serial_combo, current)
            else:
                self.serial_combo.setCurrentIndex(0)
        finally:
            self._suspend_signals = previous

    def _sync_number_controls(self, code: str) -> None:
        """把一条完整编号拆回三个前缀 / 年份 / 序号控件。"""
        if not str(code or "").strip():
            self._number_managed = True
            return
        segments = engine.split_archive_segments(code)
        if not segments:
            self._number_managed = False
            return
        prefix1, prefix2, prefix3, year, serial = segments
        previous = self._suspend_signals
        self._suspend_signals = True
        try:
            for position, (combo, value) in enumerate(zip(self.prefix_combos, (prefix1, prefix2, prefix3))):
                if position == 0 and combo.findText(value) < 0:
                    combo.addItem(value)
                self._set_combo_text(combo, value)
            index = self.year_combo.findData(year)
            if index >= 0:
                self.year_combo.setCurrentIndex(index)
            else:
                self.year_combo.setEditText(str(year))
            self._last_year = year
            self._refresh_auto_serial()
            self._rebuild_serial_choices()
            self._set_combo_text(
                self.serial_combo, f"{serial:0{engine.ARCHIVE_SERIAL_DIGITS}d}")
        finally:
            self._suspend_signals = previous
        # 历史 3 位旧编号只回填控件、不改写原编号
        self._number_managed = engine.is_managed_archive_no(code)

    def _compose_into_preview(self) -> None:
        """由五段控件 + 校验码合成完整编号。"""
        edit = self.number_edits.get("archive_no")
        if edit is None or not self._number_managed:
            return
        prefixes = self._prefix_values()
        serial = self._selected_serial()
        if not all(prefixes) or not serial:
            if edit.text():
                previous = self._suspend_signals
                self._suspend_signals = True
                try:
                    edit.clear()
                finally:
                    self._suspend_signals = previous
            return
        year = self._selected_year() or engine.default_year()
        base = engine.compose_archive_no(*prefixes, year, serial)
        code = engine.with_fingerprint(base, self._collect_data())
        if edit.text() == code:
            return
        previous = self._suspend_signals
        self._suspend_signals = True
        try:
            edit.setText(code)
        finally:
            self._suspend_signals = previous

    def _on_number_part_changed(self, *_args) -> None:
        """前缀 / 序号改动后重组编号。"""
        if self._suspend_signals:
            return
        self._number_managed = True
        self._on_field_changed()

    def _on_year_changed(self, *_args) -> None:
        """切换/输入年份后重算下一个序号并重建序号列表。"""
        if self._suspend_signals:
            return
        year = self._selected_year()
        if year == self._last_year:
            return
        self._last_year = year
        self._number_managed = True
        self._refresh_auto_serial()
        self._rebuild_serial_choices()
        self._on_field_changed()

    def _apply_auto_number(self) -> None:
        """按所选年份（自动=本机年份）把序号重置为下一个可用值。"""
        self._number_managed = True
        self._refresh_auto_serial()
        self._rebuild_serial_choices()
        previous = self._suspend_signals
        self._suspend_signals = True
        try:
            self.serial_combo.setCurrentIndex(0)
        finally:
            self._suspend_signals = previous
        self._last_year = self._selected_year()
        self._compose_into_preview()
        self._on_field_changed()

    def _on_field_changed(self, *_args) -> None:
        if self._suspend_signals:
            return
        self._compose_into_preview()
        self._validate_required()
        self._refresh_notes()
        self._schedule_preview()
        self._save_timer.start()

    def _on_usage_edited(self) -> None:
        if self._suspend_signals:
            return
        self._usage_auto = False
        self._schedule_preview()
        self._save_timer.start()

    def _on_usage_reset(self) -> None:
        art_type = self._selected("art_type")
        self._suspend_signals = True
        try:
            self.usage_edit.setPlainText(engine.ART_TYPE_USAGE.get(art_type, engine.DEFAULT_USAGE))
        finally:
            self._suspend_signals = False
        self._usage_auto = True
        self._schedule_preview()

    def _on_check_toggled(self, checked: bool) -> None:
        sender = self.sender()
        if self._suspend_signals:
            return
        # 单选组：新勾选时清掉同组其他项；单选同样允许全部取消
        for group in engine.CHECK_GROUPS:
            if not group["single"]:
                continue
            widgets = self._checkbox_widgets.get(group["key"], {})
            if sender not in widgets.values():
                continue
            item = next(name for name, widget in widgets.items() if widget is sender)
            if checked:
                self._suspend_signals = True
                try:
                    for other_item, widget in widgets.items():
                        if widget is not sender:
                            widget.setChecked(False)
                finally:
                    self._suspend_signals = False
            if group["key"] == "art_type":
                is_other = item == "其他"
                if checked:
                    self._apply_type_usage(item)
            if group["key"] == "cert_status":
                self.date_edits["renew_until"].setEnabled(checked and item == "已续签")
            break
        self._sync_other_edits()
        self._validate_required()
        self._schedule_preview()
        self._save_timer.start()

    def _apply_type_usage(self, art_type: str) -> None:
        """勾选作品类型后自动匹配用途摘要（用户手改过则不覆盖）。"""
        if not self._usage_auto:
            return
        text = engine.ART_TYPE_USAGE.get(art_type, engine.DEFAULT_USAGE)
        if art_type == "其他":
            text = engine.DEFAULT_USAGE
        if self.usage_edit.toPlainText() != text:
            self._suspend_signals = True
            try:
                self.usage_edit.setPlainText(text)
            finally:
                self._suspend_signals = False

    def _selected(self, key: str) -> str:
        for item, widget in self._checkbox_widgets.get(key, {}).items():
            if widget.isChecked():
                return item
        return ""

    def _schedule_preview(self) -> None:
        if hasattr(self, "_preview_timer"):
            self._preview_timer.start()

    # ==================== 预览 ====================

    def _refresh_preview(self) -> None:
        data = self._collect_data()
        self._validate_required()
        try:
            self._preview_pages = engine.render_pages(data, self._images)
        except Exception as exc:  # 预览失败不应打断录入
            self.preview_status.setText(f"预览失败：{exc}")
            return
        self._preview_scaled_width = None
        self._scale_preview()
        required = [label for _key, label in engine.required_missing(data)]
        if required:
            text = f"必填待补齐 {len(required)} 项：" + "、".join(required[:5])
            if len(required) > 5:
                text += "…"
            self.preview_status.setText(text)
        else:
            mark = " · 自动水印" if data.auto_watermark and data.watermark_text() else ""
            self.preview_status.setText(
                f"可生成 · {data.archive_no or '未编号'} · {len(self._images)} 张图片{mark}"
            )
        self.preview_status.setToolTip(f"输出目录：{self._out_dir}")

    def _on_preview_scale_selected(self, index: int) -> None:
        self._set_preview_zoom(self.preview_scale.itemData(index))

    def _set_preview_zoom(self, mode: str | float) -> None:
        self._preview_zoom = mode
        text = "适配宽度" if mode == "fit" else f"{float(mode) * 100:g}%"
        blocked = self.preview_scale.blockSignals(True)
        try:
            self.preview_scale.setCurrentIndex(self.preview_scale.findData(mode))
            self.preview_scale.setEditText(text)
        finally:
            self.preview_scale.blockSignals(blocked)
        self._scale_preview()

    def _commit_preview_scale(self) -> None:
        text = self.preview_scale.currentText().strip()
        if text == "适配宽度":
            self._set_preview_zoom("fit")
            return
        if re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?%?", text):
            percent = float(text.removesuffix("%"))
            if 10 <= percent <= 200:
                self._set_preview_zoom(percent / 100)
                return
        self._set_preview_zoom(self._preview_zoom)
        self.app.toast("缩放比例需为 10–200%，最多两位小数；请输入后按 Enter", "warning")

    def _preview_target_width(self) -> int:
        """按缩放选项算出预览像素宽度；适配宽度时跟随预览区实际宽度。"""
        mode = self._preview_zoom
        if mode == "fit":
            margins = self._preview_scroll.widget().layout().contentsMargins()
            label = self.preview_labels[0]
            label.ensurePolished()
            insets = label.contentsMargins()
            width = (self._preview_scroll.viewport().width()
                     - margins.left() - margins.right()
                     - insets.left() - insets.right() - 2 * label.margin())
            return max(1, min(_PREVIEW_MAX_WIDTH, width))
        return int(_PREVIEW_BASE_WIDTH * float(mode))

    def _scale_preview(self, *_args) -> None:
        """把已渲染的两页缩放到当前比例（不重新排版，切换很快）。"""
        if not self._preview_pages or not hasattr(self, "preview_scale"):
            return
        width = self._preview_target_width()
        self.preview_scale_actual.setText(f"{width / _PREVIEW_BASE_WIDTH * 100:.1f}%")
        if self._preview_scaled_width == width:
            return
        for label, page in zip(self.preview_labels, self._preview_pages):
            height = max(1, int(page.height * width / page.width))
            scaled = page.resize((width, height), PILImage.LANCZOS)
            buffer = scaled.tobytes()
            image = QImage(buffer, scaled.width, scaled.height,
                           scaled.width * 3, QImage.Format_RGB888).copy()
            label.setPixmap(QPixmap.fromImage(image))
            insets = label.contentsMargins()
            label.setFixedSize(
                image.width() + insets.left() + insets.right() + 2 * label.margin(),
                image.height() + insets.top() + insets.bottom() + 2 * label.margin())
        self._preview_scaled_width = width

    def eventFilter(self, watched, event):  # noqa: N802 - Qt 命名
        if (hasattr(self, "preview_scale") and watched is self.preview_scale.lineEdit()
                and event.type() == QEvent.Type.KeyPress):
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._commit_preview_scale()
                return True
            if event.key() == Qt.Key.Key_Escape:
                self._set_preview_zoom(self._preview_zoom)
                return True
        if (hasattr(self, "_preview_scroll") and watched is self._preview_scroll.viewport()
                and event.type() == QEvent.Type.Resize and self._preview_zoom == "fit"
                and self._preview_pages):
            self._preview_scale_timer.start()
        return super().eventFilter(watched, event)

    # ==================== 图片 ====================

    def _refresh_image_list(self) -> None:
        self.image_list.clear()
        for index, path in enumerate(self._images, start=1):
            self.image_list.addItem(f"{index:02d}  {path.name}")

    def _on_add_images(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择作品图 / 水印样本", "",
            "图片 (*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff *.psd);;所有文件 (*.*)",
        )
        if not paths:
            return
        added = 0
        for item in paths:
            path = Path(item)
            if path.is_file() and path not in self._images and len(self._images) < engine.MAX_IMAGES:
                self._images.append(path)
                added += 1
        if len(self._images) >= engine.MAX_IMAGES and added:
            self.app.toast(f"最多 {engine.MAX_IMAGES} 张，其余未加入", "warning")
        self._refresh_image_list()
        self._schedule_preview()
        self._save_timer.start()

    def _on_remove_images(self) -> None:
        rows = sorted({index.row() for index in self.image_list.selectedIndexes()}, reverse=True)
        for row in rows:
            if 0 <= row < len(self._images):
                self._images.pop(row)
        self._refresh_image_list()
        self._schedule_preview()
        self._save_timer.start()

    def _on_clear_images(self) -> None:
        self._images.clear()
        self._refresh_image_list()
        self._schedule_preview()
        self._save_timer.start()

    def _move_image(self, delta: int) -> None:
        rows = sorted({index.row() for index in self.image_list.selectedIndexes()})
        if not rows:
            return
        for row in (rows if delta < 0 else reversed(rows)):
            target = row + delta
            if 0 <= target < len(self._images):
                self._images[row], self._images[target] = self._images[target], self._images[row]
        self._refresh_image_list()
        new_rows = [max(0, min(len(self._images) - 1, row + delta)) for row in rows]
        for row in new_rows:
            self.image_list.item(row).setSelected(True)
        self._schedule_preview()
        self._save_timer.start()

    # ==================== 历史记录 ====================

    def _refresh_history(self) -> None:
        try:
            self._history_records = certificate_history.load_records()
        except OSError:
            self._history_records = []
        self._refresh_prefix_options()
        self._filter_history()

    def _refresh_prefix_options(self) -> None:
        """第一段补历史值；第二/三段仅列管理清单，保留当前字面值。"""
        if not getattr(self, "prefix_combos", None):
            return
        for position, combo in enumerate(self.prefix_combos):
            if position:
                current = combo.currentText()
                blocked = combo.blockSignals(True)
                try:
                    combo.clear()
                    combo.addItems(self._prefix_catalog[f"prefix{position + 1}"])
                    self._set_combo_text(combo, current)
                finally:
                    combo.blockSignals(blocked)
                continue
            used = [combo.itemText(index) for index in range(combo.count())]
            for record in self._history_records:
                segments = engine.split_archive_segments(
                    str(record.get("archive_no") or ""))
                if not segments:
                    continue
                value = segments[position]
                if value not in used:
                    combo.blockSignals(True)
                    try:
                        combo.addItem(value)
                    finally:
                        combo.blockSignals(False)
                    used.append(value)

    def _filter_history(self) -> None:
        if not hasattr(self, "history_list"):
            return
        query = self.history_search.text().strip().lower()
        current = self.history_list.currentItem()
        current_id = current.data(Qt.UserRole) if current else None
        valid_ids = {str(record.get("id") or "") for record in self._history_records}
        self._history_selected_ids.intersection_update(valid_ids)
        blocked = self.history_list.blockSignals(True)
        try:
            self.history_list.clear()
            for record in self._history_records:
                haystack = " ".join(
                    str(record.get(key) or "")
                    for key in ("title", "archive_no", "author_name")
                ).lower()
                if query and query not in haystack:
                    continue
                title = record.get("title") or "（未命名作品）"
                code = record.get("archive_no") or "未编号"
                item = QListWidgetItem(
                    f"{title}\n{code} · {record.get('saved_at') or ''} · "
                    f"{record.get('status') or '有效'}"
                )
                item.setToolTip(item.text())
                item.setData(Qt.UserRole, str(record.get("id") or ""))
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if str(record.get("id") or "")
                                   in self._history_selected_ids else Qt.CheckState.Unchecked)
                self.history_list.addItem(item)
                if item.data(Qt.UserRole) == current_id:
                    self.history_list.setCurrentItem(item)
            if self.history_list.count() == 0:
                placeholder = QListWidgetItem("还没有证书记录，生成证书后会显示在这里" if not query else
                                              "没有匹配的记录，可清除筛选查看全部")
                placeholder.setFlags(Qt.NoItemFlags)
                self.history_list.addItem(placeholder)
        finally:
            self.history_list.blockSignals(blocked)
        self._update_history_selection()

    def _selected_history_records(self) -> list[dict]:
        return [record for record in self._history_records
                if str(record.get("id") or "") in self._history_selected_ids]

    def _on_history_check_changed(self, item: QListWidgetItem) -> None:
        record_id = item.data(Qt.UserRole)
        if not record_id:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self._history_selected_ids.add(str(record_id))
        else:
            self._history_selected_ids.discard(str(record_id))
        self._update_history_selection()

    def _select_visible_history(self) -> None:
        self._history_selected_ids.update(
            str(item.data(Qt.UserRole)) for index in range(self.history_list.count())
            if (item := self.history_list.item(index)).data(Qt.UserRole))
        self._filter_history()

    def _clear_history_selection(self) -> None:
        self._history_selected_ids.clear()
        self._filter_history()

    def _update_history_selection(self) -> None:
        visible_ids = {str(item.data(Qt.UserRole)) for index in range(self.history_list.count())
                       if (item := self.history_list.item(index)).data(Qt.UserRole)}
        count = len(self._history_selected_ids)
        hidden = len(self._history_selected_ids - visible_ids)
        self.history_selection_label.setText(
            f"已勾选 {count} 条" + (f"（筛选外 {hidden} 条）" if hidden else ""))
        active = getattr(self, "_evidence_cancel", None) is not None
        self.history_select_all_btn.setEnabled(bool(visible_ids) and not active)
        self.history_clear_selection_btn.setEnabled(bool(count) and not active)
        if not active:
            self.history_export_btn.setEnabled(bool(count))

    def _current_record(self) -> dict | None:
        item = self.history_list.currentItem()
        if item is None:
            return None
        record_id = item.data(Qt.UserRole)
        if not record_id:
            return None
        return next(
            (record for record in self._history_records
             if str(record.get("id")) == str(record_id)),
            None,
        )

    def _on_history_load(self) -> None:
        record = self._current_record()
        if record is None:
            self.app.toast("先选中一条历史记录", "warning")
            return
        self._restore_form(record.get("data") or {})
        self._refresh_notes()
        self._refresh_preview()
        self._save_timer.start()
        self.left_tabs.setCurrentIndex(0)
        self.app.toast("已载入历史数据（不含图片）")

    def _on_history_delete(self) -> None:
        record = self._current_record()
        if record is None:
            self.app.toast("先选中一条历史记录", "warning")
            return
        self._delete_history_record(record)

    def _on_history_export(self) -> None:
        active = getattr(self, "_evidence_cancel", None)
        if active is not None:
            active.set()
            self.history_export_btn.setEnabled(False)
            self.history_export_btn.setText("正在取消")
            return
        generating = getattr(self, "export_btn", None)
        if generating is not None and not generating.isEnabled():
            self.app.toast("证书正在生成，请完成后再导出证据", "warning")
            return
        records = self._selected_history_records()
        if not records:
            self.app.toast("先勾选需要导出的证书记录", "warning")
            return
        if len(records) > certificate_evidence.MAX_BATCH_RECORDS:
            self.app.toast(f"每次最多导出 {certificate_evidence.MAX_BATCH_RECORDS} 条记录，请减少勾选", "warning")
            return
        dialog = EvidenceExportDialog(records, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            dialog.password_edit.clear()
            dialog.confirm_edit.clear()
            return
        password = dialog.password_edit.text()
        extras = tuple(dialog.extra_files)
        dialog.password_edit.clear()
        dialog.confirm_edit.clear()
        target, _ = QFileDialog.getSaveFileName(
            self, "保存加密证据包", str(self._out_dir / "certificate-evidence.zip"),
            "加密 ZIP (*.zip)", options=QFileDialog.Option.DontConfirmOverwrite)
        if not target:
            return
        if not target.lower().endswith(".zip"):
            target += ".zip"
        if Path(target).exists():
            self.app.toast("同名文件已存在，请使用新的文件名", "warning")
            return
        record_ids = tuple(str(record["id"]) for record in records)
        output_root = self._out_dir
        cancel = threading.Event()
        self._evidence_cancel = cancel
        self.history_export_btn.setText("取消导出")
        widgets = [widget for widget in (*self._history_mutation_buttons, self.history_list,
                   self.history_search, self.history_select_all_btn,
                   self.history_clear_selection_btn, getattr(self, "export_btn", None),
                   getattr(self, "word_btn", None)) if widget is not None]
        enabled_before = [(widget, widget.isEnabled()) for widget in widgets]
        for widget in widgets:
            widget.setEnabled(False)
        self.evidence_progress.setRange(0, 0)
        self.evidence_progress.show()

        def progress(done, total):
            post_to_main(self.evidence_progress.setRange, 0, 100)
            post_to_main(self.evidence_progress.setValue,
                         min(100, int(done / total * 100)) if total else 0)

        def work():
            try:
                return certificate_evidence.export_bundle(
                    list(record_ids), password, target, output_root=output_root,
                    extra_files=extras, is_cancelled=cancel.is_set, on_progress=progress)
            except certificate_evidence.EvidenceCancelled:
                return {"cancelled": True}

        def done(result, error):
            self._evidence_cancel = None
            self.history_export_btn.setText("加密导出")
            for widget, enabled in enabled_before:
                widget.setEnabled(enabled)
            self._update_history_selection()
            self.evidence_progress.hide()
            if error:
                self.app.toast(f"证据导出失败：{error}", "error")
                return
            if result.get("cancelled"):
                self.app.toast("已取消证据导出", "info")
                return
            warnings = result.get("warnings") or []
            count = result.get("record_count", len(record_ids))
            if warnings:
                summary = QMessageBox(self)
                summary.setWindowTitle("证据包已导出")
                summary.setText(f"已导出 {count} 条记录、{result.get('file_count', 0)} 个材料文件"
                                f"至 {Path(target).name}。\n\n部分材料有缺失或来源提示，"
                                "可展开详情核对；同样的提示已写入加密包。请保管好导出密码。")
                summary.setDetailedText("\n".join(warnings))
                summary.exec()
            else:
                self.app.toast(f"已导出 {count} 条记录至 {Path(target).name}", "success")

        run_bg(work, done, owner=self)

    def _on_history_menu(self, pos) -> None:
        """历史列表右键：载入 / 删除并保留序号 / 删除并作废序号。"""
        item = self.history_list.itemAt(pos)
        if item is None or not item.data(Qt.UserRole):
            return
        self.history_list.setCurrentItem(item)
        record = self._current_record()
        if record is None:
            return
        menu = QMenu(self)
        load_action = menu.addAction("载入这条记录")
        menu.addSeparator()
        keep_action = menu.addAction("删除记录（保留序号）")
        void_action = menu.addAction("删除记录并作废序号")
        chosen = menu.exec(self.history_list.mapToGlobal(pos))
        if chosen is load_action:
            self._on_history_load()
        elif chosen is keep_action:
            self._delete_history_record(record, voided=False)
        elif chosen is void_action:
            self._delete_history_record(record, voided=True)

    def _delete_history_record(self, record: dict, *, voided: bool | None = None) -> None:
        """删除历史记录；`voided` 为空时弹窗让用户选保留还是作废序号。"""
        title = record.get("title") or "未命名作品"
        if voided is None:
            box = QMessageBox(self)
            box.setWindowTitle("删除历史记录")
            box.setText(
                f"删除「{title}」这条记录？\n\n"
                "保留序号：序号继续占用，自动编号往后顺延；\n"
                "作废序号：标记为不再使用，自动编号也不会再发到它。")
            keep_btn = box.addButton("保留序号", QMessageBox.ButtonRole.AcceptRole)
            void_btn = box.addButton("作废序号", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(keep_btn)
            box.exec()
            clicked = box.clickedButton()
            if clicked not in (keep_btn, void_btn):
                return
            voided = clicked is void_btn
        segments = engine.split_archive_segments(str(record.get("archive_no") or ""))
        certificate_history.delete_record(str(record.get("id")))
        if segments:
            certificate_history.retire_serial(
                segments[3], segments[4], voided=bool(voided), note=title)
        self._refresh_history()
        self._refresh_auto_serial()
        self._rebuild_serial_choices()
        self.app.toast("已删除历史记录，序号已作废" if voided else "已删除历史记录，序号已保留")

    def _on_history_clear(self) -> None:
        if not self._history_records:
            return
        if QMessageBox.question(
            self, "清空历史记录",
            f"清空全部 {len(self._history_records)} 条历史记录？\n\n"
            "这些记录的序号会一并作废，自动编号不再使用它们。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        for record in list(self._history_records):
            segments = engine.split_archive_segments(str(record.get("archive_no") or ""))
            if segments:
                certificate_history.retire_serial(
                    segments[3], segments[4], voided=True,
                    note=str(record.get("title") or ""))
        certificate_history.clear_records()
        self._refresh_history()
        self._refresh_auto_serial()
        self._rebuild_serial_choices()

    # ==================== 文档导入 ====================

    def _on_import(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "导入协议文档 / 填写表", "",
            "协议与填写表 (*.txt *.md *.docx *.pdf *.xlsx *.xlsm);;所有文件 (*.*)",
        )
        if not path:
            return
        self.source_label.setText("正在解析…")

        def work():
            return engine.parse_file(path)

        def done(result, error):
            if error or not result:
                self.source_label.setText("解析失败")
                self.app.toast(f"解析失败：{error}", "error")
                return
            self._apply_parse(result)

        run_bg(work, done, owner=self)

    def _on_paste(self) -> None:
        dialog = TextPasteDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return
        text = dialog.text().strip()
        if not text:
            self.app.toast("没有粘贴内容", "warning")
            return
        self._apply_parse(engine.parse_document(text, source="粘贴文本"))

    def _on_auto_number(self) -> None:
        self._apply_auto_number()

    def _existing_codes(self) -> list[str]:
        codes: list[str] = []
        try:
            for path in self._out_dir.glob("*_内部认证证书*"):
                codes.append(path.name)
        except OSError:
            pass
        try:
            for record in certificate_history.load_records():
                codes.append(str(record.get("archive_no") or ""))
            # 删除历史时保留/作废的序号也要占用，自动编号不再发到它们
            codes.extend(certificate_history.retired_codes())
        except OSError:
            pass
        return codes

    def _on_pick_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择证书输出目录", str(self._out_dir))
        if not path:
            return
        self._out_dir = Path(path)
        self._custom_out_dir = True
        self.dir_btn.setToolTip(str(self._out_dir))
        self._refresh_auto_serial()
        self._rebuild_serial_choices()
        self._compose_into_preview()
        self._save_timer.start()
        self._refresh_preview()

    # ==================== 导出 ====================

    def _prepare_output(self) -> Path:
        if not self._custom_out_dir:
            self._out_dir = export_output_dir("certificate")
        else:
            self._out_dir.mkdir(parents=True, exist_ok=True)
        return self._out_dir

    def _on_export(self) -> None:
        data = self._collect_data()
        missing = engine.missing_fields(data)
        if missing:
            QMessageBox.warning(self, "还差必填项", "请先补齐：\n\n" + "\n".join(f"· {item}" for item in missing))
            return
        if not self._confirm_required(data):
            return
        try:
            out_dir = self._prepare_output()
        except OSError as exc:
            self.app.toast(f"输出目录不可写：{exc}", "error")
            return
        images = list(self._images)
        self.export_btn.setEnabled(False)
        self.app.toast("正在生成证书…")

        def work():
            result = engine.export_certificate(data, images, out_dir)
            paths = list(result.png_paths) + [result.pdf_path] + list(result.watermarked_paths)
            try:
                evidence = certificate_evidence.capture_evidence(paths)
            except (OSError, ValueError):
                evidence = None
            return result, evidence

        def done(result, error):
            self.export_btn.setEnabled(True)
            if error or result is None:
                self.app.toast(f"生成失败：{error}", "error")
                return
            result, evidence = result
            folder = Path(result.folder_path or out_dir)
            self.app.toast(
                f"已生成 {result.page_count} 页 PNG + PDF，并打包 zip"
                + (f"，水印件 {len(result.watermarked_paths)} 张"
                   if result.watermarked_paths else "")
            )
            try:
                certificate_history.save_record(data, evidence=evidence)
            except OSError:
                pass
            self._refresh_history()
            self._save_config()
            extra = (f"\n已加水印作品图：水印件/ 共 {len(result.watermarked_paths)} 张"
                     if result.watermarked_paths else "")
            answer = QMessageBox.question(
                self, "生成完成",
                f"证书文件夹：\n{folder}\n\n"
                f"附属压缩包：\n{result.zip_path}\n\n"
                f"2 页 PNG（300dpi）+ 合并 PDF。{extra}\n是否打开证书文件夹？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes,
            )
            if answer == QMessageBox.Yes:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

        run_bg(work, done, owner=self)

    def _on_export_docx(self) -> None:
        """导出 Word：证书页 + 完整协议（正文 + 附件一 + 附件二）。"""
        data = self._collect_data()
        missing = engine.missing_fields(data)
        if missing:
            QMessageBox.warning(
                self, "还差必填项",
                "请先补齐：\n\n" + "\n".join(f"· {item}" for item in missing))
            return
        if not self._confirm_required(data):
            return
        try:
            path = engine.export_docx(data, self._prepare_output())
            evidence = certificate_evidence.capture_evidence([path])
            certificate_history.save_record(data, evidence=evidence)
        except Exception as exc:  # noqa: BLE001 - 导出失败直接提示
            self.app.toast(f"导出 Word 失败：{exc}", "error")
            return
        self.app.toast(f"已导出 Word 到证书文件夹：{Path(path).name}", "success")
        self._refresh_history()
        self._save_config()
    def _on_export_docx_sample(self) -> None:
        """导出授权协议样本 Word：内置示意内容，单独一个 .docx 便于转发。"""
        try:
            path = engine.export_docx_sample(self._prepare_output())
        except Exception as exc:  # noqa: BLE001 - 导出失败直接提示
            self.app.toast(f"导出样本 Word 失败：{exc}", "error")
            return
        self.app.toast(f"已导出样本 Word：{Path(path).name}（输出目录根部）", "success")
    def _on_clear_fields(self) -> None:
        """清空表单全部已填字段（图片列表保留），需二次确认。"""
        answer = QMessageBox.question(
            self, "清空字段",
            "清空当前表单全部已填内容？\n\n"
            "作品、署名、编号等字段将全部移除，图片列表保留，此操作不可恢复。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        self._restore_form({})
        self._refresh_preview()
        self._save_config()
        self.app.toast("已清空表单字段（图片列表保留）")
