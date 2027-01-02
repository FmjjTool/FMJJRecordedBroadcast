"""作品直传的字段确认窗口与桌面任务反馈，供采集结果和资产库共用。"""

from collections import Counter
from copy import deepcopy
import threading

from PySide6.QtCore import QDate, QDateTime, Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDateTimeEdit, QDialog, QDialogButtonBox, QFormLayout,
    QFrame, QGroupBox, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
    QPlainTextEdit, QProgressDialog, QScrollArea, QSplitter, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from gui_qt.common import post_to_main, run_bg
from toolbox.utils import platform_cn


def _upload_error(error):
    """只呈现可操作的业务错误，不直接回显网络响应或本地异常。"""
    text = str(error or "")
    if text.startswith(("请一次选择", "本批记录", "数据防护已阻止写入：本批记录数",
                        "另一个上传任务", "刷新状态", "本批新增下拉选项",
                        "新增选项不在", "字段映射已变化", "无法唯一核对作品链接",
                        "读回时原帖链接", "新增记录未查回", "读回不一致",
                        "下拉选项未唯一匹配", "官方动态记录或链接列异常",
                        "上传任务未启动", "核验任务未启动", "已停止，")):
        return text
    if "原帖链接查回" in text or "写入结果" in text:
        return "写入结果未知，已停止。"
    if any(code in text for code in ("ret=37019", "ret=10302", "ret=10303", "ret=10313")):
        return "腾讯文档授权已失效，请检查登录状态后重新核验。"
    if any(code in text for code in ("ret=10007", "ret=10011")):
        return "当前账号没有官方动态表的访问权限，请核对授权范围。"
    if "字段" in text or "发布时间" in text:
        return "请检查作品的发布时间、必填内容和官方动态表的字段配置。"
    return "请检查腾讯文档服务状态和官方动态表的访问权限，再重新核验。"


def _label(text, role=None):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    if role:
        label.setProperty("role", role)
    return label


upload_error = _upload_error


class UploadReviewDialog(QDialog):
    """在同一个确认窗内选择作品、查看最终值并直接补改字段。"""

    def __init__(self, parent, review):
        super().__init__(parent)
        self._review = review
        self._current_index = None
        self._editors = {}
        self._changed = False
        self._loading = False
        self._options = {}
        self._review_error = ""
        self._upload_btn = None
        self.setWindowTitle("编辑并上传" if review.count else "作品核验结果")
        self.setProperty("windowSurface", True)
        self.setMinimumSize(420, 360)
        area = self.screen().availableGeometry()
        self.resize(min(1040, area.width() - 48), min(720, area.height() - 80))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        target = QFrame()
        target.setProperty("variant", "toolbar")
        target_layout = QVBoxLayout(target)
        target_layout.setContentsMargins(12, 10, 12, 10)
        target_layout.addWidget(_label(
            f"封茗囧菌数据汇总库 · 官方动态 · 采用方案：{review.plan_name}", "sectionTitle"))
        counts = Counter(row["status"] for row in review.rows)
        target_layout.addWidget(_label("    ".join(f"{name} {count} 条"
                                                     for name, count in counts.items())))
        layout.addWidget(target)
        self._splitter = QSplitter(Qt.Horizontal)
        self._listing = QListWidget()
        self._listing.setWordWrap(True)
        self._listing.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._listing.setMinimumWidth(160)
        self._splitter.addWidget(self._listing)
        self._field_group = QGroupBox("本次上传字段")
        field_layout = QVBoxLayout(self._field_group)
        self._plan_label = _label(f"采用方案：{review.plan_name}")
        field_layout.addWidget(self._plan_label)
        self._identity = _label("选择左侧作品，查看并修改本次上传值。")
        field_layout.addWidget(self._identity)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setFrameShape(QFrame.NoFrame)
        field_layout.addWidget(self._scroll, 1)
        self._error = _label("")
        self._error.setProperty("role", "caption")
        self._error.hide()
        field_layout.addWidget(self._error)
        self._splitter.addWidget(self._field_group)
        self._splitter.setStretchFactor(0, 2)
        self._splitter.setStretchFactor(1, 3)
        layout.addWidget(self._splitter, 1)
        self._option_group = QGroupBox("本批新增选项")
        option_layout = QVBoxLayout(self._option_group)
        self._option_values = _label("")
        option_layout.addWidget(self._option_values)
        self.allow_options = QCheckBox("允许新建以上下拉选项（仅本次）")
        self.allow_options.toggled.connect(self._update_upload_button)
        option_layout.addWidget(self.allow_options)
        self._option_group.hide()
        layout.addWidget(self._option_group)
        layout.addWidget(_label("只新增勾选作品；修改只用于本次上传，不改采集原文。" if review.count else
                                "本次仅显示核验结果，未上传作品。", "caption"))
        buttons = QDialogButtonBox()
        cancel = buttons.addButton("取消" if review.count else "关闭", QDialogButtonBox.ActionRole)
        cancel.clicked.connect(self.reject)
        cancel.setDefault(True)
        cancel.setFocus()
        if review.count:
            self._upload_btn = buttons.addButton("确认上传", QDialogButtonBox.ActionRole)
            self._upload_btn.setProperty("variant", "primary")
            self._upload_btn.setAutoDefault(False)
            self._upload_btn.clicked.connect(self.accept)
        layout.addWidget(buttons)
        self._edit_timer = QTimer(self)
        self._edit_timer.setSingleShot(True)
        self._edit_timer.setInterval(250)
        self._edit_timer.timeout.connect(self._flush_current)
        for number, row in enumerate(review.rows):
            item = QListWidgetItem(self._row_text(number))
            item.setData(Qt.UserRole, number)
            if row["status"] == "待上传" and review.count:
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
                item.setCheckState(Qt.Checked)
            else:
                item.setFlags(item.flags() & ~Qt.ItemIsUserCheckable)
            self._listing.addItem(item)
        self._listing.currentRowChanged.connect(self._select_row)
        self._listing.itemChanged.connect(self._selection_changed)
        self._sync_options()
        first = next((i for i, row in enumerate(review.rows) if row["status"] == "待上传"), 0)
        if review.rows:
            self._listing.setCurrentRow(first)
        self._field_group.setVisible(bool(review.count))

    def _row_text(self, index):
        row = self._review.rows[index]
        title = " ".join(row["title"].split())[:120]
        return f"{index + 1}. {row['status']}  {title}\n{platform_cn(row.get('platform', ''))} · {row.get('detail', '')}"

    def selected_row_indexes(self):
        return [int(self._listing.item(i).data(Qt.UserRole))
                for i in range(self._listing.count())
                if self._listing.item(i).flags() & Qt.ItemIsUserCheckable
                and self._listing.item(i).checkState() == Qt.Checked]

    def _selection_changed(self, _item=None):
        self._sync_options()

    def _select_row(self, index):
        if self._loading or index < 0:
            return
        if not self._flush_current():
            self._loading = True
            self._listing.setCurrentRow(self._current_index)
            self._loading = False
            return
        row = self._review.rows[index]
        try:
            fields = self._review.editable_fields(index) if row["status"] == "待上传" else []
        except (ValueError, RuntimeError) as error:
            self._review_error = str(error)
            self._error.setText(self._review_error)
            self._error.show()
            self._loading = True
            self._listing.setCurrentRow(self._current_index if self._current_index is not None else -1)
            self._loading = False
            self._update_upload_button()
            return
        self._loading = True
        self._current_index = index
        self._editors = {}
        container = QWidget()
        form = QFormLayout(container)
        form.setContentsMargins(4, 8, 8, 8)
        form.setSpacing(8)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self._identity.setText(f"{row.get('key') or '未核验作品'}\n{row.get('detail', '')}")
        for field in fields:
            name, value = field["name"], str(field.get("value") or "")
            kind = field["kind"]
            if kind == "multiline":
                editor = QPlainTextEdit()
                editor.setMinimumHeight(72)
                editor.setMaximumHeight(120)
                editor.setPlainText(value)
                editor.textChanged.connect(self._edited)
            elif kind == "choice":
                editor = QComboBox()
                editor.setEditable(True)
                editor.setInsertPolicy(QComboBox.NoInsert)
                editor.setMinimumContentsLength(8)
                editor.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
                editor.addItems(field.get("choices") or [])
                editor.setCurrentText(value)
                editor.currentTextChanged.connect(self._edited)
            elif kind == "datetime":
                editor = QDateTimeEdit()
                editor.setCalendarPopup(True)
                editor.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
                editor.setSpecialValueText("未填写")
                parsed = QDateTime.fromString(value.replace("T", " "), "yyyy-MM-dd HH:mm:ss")
                if not parsed.isValid():
                    parsed = QDateTime.fromString(value, Qt.ISODate)
                editor.setDateTime(parsed if parsed.isValid() else editor.minimumDateTime())
                if not parsed.isValid():
                    today = QDate.currentDate()
                    editor.calendarWidget().setCurrentPage(today.year(), today.month())
                editor.dateTimeChanged.connect(self._edited)
            else:
                editor = QLineEdit(value)
                editor.textEdited.connect(self._edited)
            editor.setFocusPolicy(Qt.StrongFocus)
            editor.setAccessibleName(field["label"])
            editor.setObjectName("uploadField_" + name)
            self._editors[name] = (kind, editor)
            if field.get('source') != value:
                editor.setToolTip(f"来源值 · {field.get('source', '')}")
            form.addRow(field["label"], editor)
            if field.get('suffix'):
                form.addRow('', _label('自动追加 · ' + field['suffix']))
        if not fields:
            form.addRow(_label("此作品不在本次新增范围内。"))
        old = self._scroll.takeWidget()
        if old is not None:
            old.deleteLater()
        self._scroll.setWidget(container)
        self._error.hide()
        self._loading = False
        self._sync_options()

    def _edited(self, *_args):
        if not self._loading:
            self._changed = True
            self._edit_timer.start()

    def _values(self):
        values = {}
        for name, (kind, editor) in self._editors.items():
            if kind == "multiline":
                value = editor.toPlainText()
            elif kind == "choice":
                value = editor.currentText()
            elif kind == "datetime":
                value = ("" if editor.dateTime() == editor.minimumDateTime() else
                         editor.dateTime().toString("yyyy-MM-dd HH:mm:ss"))
            else:
                value = editor.text()
            values[name] = value
        return values

    def _flush_current(self, *, show_error=True):
        self._edit_timer.stop()
        if self._current_index is None or not self._editors:
            return True
        try:
            self._review.edit_fields(self._current_index, self._values())
        except (ValueError, RuntimeError) as error:
            self._review_error = str(error)
            if show_error:
                self._error.setText(self._review_error)
                self._error.show()
            self._update_upload_button()
            return False
        self._error.hide()
        self._loading = True
        self._listing.item(self._current_index).setText(self._row_text(self._current_index))
        self._loading = False
        self._sync_options()
        return True

    def _sync_options(self):
        if not self._review.count:
            return
        try:
            options = self._review.new_options_for_selection(self.selected_row_indexes())
        except (ValueError, RuntimeError) as error:
            self._review_error = str(error)
            self._error.setText(self._review_error)
            self._error.show()
            self._update_upload_button()
            return
        if self._review_error:
            self._review_error = ""
            self._error.hide()
        if options != self._options:
            self.allow_options.setChecked(False)
            self._options = options
        self._option_values.setText("\n".join(f"{name}：{'、'.join(values)}"
                                                for name, values in options.items()))
        self._option_group.setVisible(bool(options))
        self._update_upload_button()

    def _update_upload_button(self, *_args):
        if self._upload_btn is not None:
            count = len(self.selected_row_indexes())
            self._upload_btn.setText(f"确认上传 {count} 条" if count else "请选择作品")
            self._upload_btn.setEnabled(bool(count) and not self._review_error
                                        and (not self._options or self.allow_options.isChecked()))

    def accept(self):
        if not self._flush_current():
            return
        for index in self.selected_row_indexes():
            error = self._review.row_error(index)
            if error:
                self._listing.setCurrentRow(index)
                self._error.setText(error)
                self._error.show()
                return
        self._sync_options()
        if self._options and not self.allow_options.isChecked():
            self.allow_options.setFocus()
            return
        try:
            self._review.set_selection(self.selected_row_indexes())
        except (ValueError, RuntimeError) as error:
            self._error.setText(str(error))
            self._error.show()
            return
        super().accept()

    def reject(self):
        if self._changed and QMessageBox.question(
                self, "放弃修改", "放弃本次字段修改并取消上传？",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        super().reject()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_splitter"):
            narrow = self.width() < 760
            self._splitter.setOrientation(Qt.Vertical if narrow else Qt.Horizontal)
            self._listing.setMaximumHeight(140 if narrow else 16777215)


def start_upload_review(parent, app, entries, *, check_only=False, single=False,
                        on_finished=None, on_result=None):
    """固定点击时的数据，复用同一核验/写入用例；不依赖任何业务页面实例。"""
    from toolbox.tcdoc import single_upload

    if getattr(parent, "_tcdoc_upload_active", False):
        app.toast("正在核验或上传，请等待本次任务结束", "info")
        return False
    if not entries or len(entries) > single_upload.MAX_SELECTION:
        app.toast(f"请一次选择 1 至 {single_upload.MAX_SELECTION} 条作品", "info")
        return False
    entries = deepcopy(entries)
    parent._tcdoc_upload_active = True
    stop = threading.Event()
    progress = QProgressDialog("正在核验官方动态…", "停止", 0, 0, parent)
    progress.setWindowTitle("核验作品" if check_only else "上传腾讯文档")
    progress.setWindowModality(Qt.NonModal)
    progress.setMinimumWidth(420)
    progress.setMinimumDuration(0)
    progress.canceled.connect(stop.set)
    parent.destroyed.connect(lambda *_: stop.set())
    progress.show()
    verified = 0
    finished = False

    def finish():
        nonlocal finished
        if finished:
            return
        finished = True
        if isValid(progress):
            progress.hide()
            progress.deleteLater()
        parent._tcdoc_upload_active = False
        if on_finished is not None and isValid(parent):
            on_finished()

    def update(text, current=None, total=None):
        if not finished and not stop.is_set() and isValid(progress):
            if (isinstance(total, int) and total > 0
                    and isinstance(current, int)):
                progress.setRange(0, total)
                progress.setValue(max(0, min(current, total)))
            progress.setLabelText(text)

    image_total = 0

    def emit(event):
        nonlocal verified, image_total
        phase = event.get("phase")
        if phase == "readback" and event.get("verified"):
            verified += 1
        if phase == "preparing":
            post_to_main(update, f"正在检查作品和图片 {event['current']} / {event['total']}…")
            return
        if phase == "image_uploaded":
            total = event.get("total")
            if isinstance(total, int) and total > 0:
                image_total = total
            current = event.get("current")
            name = str(event.get("name") or "").strip()
            if (isinstance(current, int) and image_total > 0):
                text = f"正在上传图片 {current} / {image_total}"
                post_to_main(update, text + (f"：{name}" if name else "…"),
                             current, image_total)
            else:
                post_to_main(update, "正在上传图片…")
            return
        messages = {"checking": "正在核验官方动态…", "preview": "正在复核云端记录…",
                    "record_created": "已写入，正在读回核验…",
                    "readback": f"已核验新增 {verified} 条"}
        if phase in messages:
            if phase in ("record_created", "readback") and image_total > 0:
                post_to_main(update, messages[phase], image_total, image_total)
            else:
                post_to_main(update, messages[phase])

    def done(receipt, error):
        if on_result is not None:
            try:
                on_result(receipt, error)
            except Exception:
                pass
        finish()
        if not isValid(parent):
            return
        if error or not receipt:
            QMessageBox.warning(parent, "上传未完成",
                                f"已读回核验 {verified} 条。{_upload_error(error)}\n"
                                "请先核对云端结果，再决定是否重新上传。")
            return
        added = receipt["added"]
        if any(not row.get("verified") for row in added):
            QMessageBox.warning(parent, "读回未通过", "请先核对官方动态表，再决定是否重新上传。")
            return
        summary = f"新增并核验 {len(added)} 条，跳过 {len(entries) - len(added)} 条"
        if receipt.get("created_options"):
            summary += f"，新增 {sum(map(len, receipt['created_options'].values()))} 个下拉选项"
        if receipt.get("comment_image_failures"):
            summary += f"，{receipt['comment_image_failures']} 张评论区图片未上传"
        app.toast(summary, "success" if added else "info")

    def prepared(review, error):
        if error or review is None or stop.is_set():
            finish()
            if isValid(parent):
                if stop.is_set():
                    app.toast("已停止核验，未上传作品", "info")
                else:
                    QMessageBox.warning(parent, "核验未完成", _upload_error(error) + "\n本次未上传作品。")
            return
        progress.hide()
        window = None
        try:
            window = UploadReviewDialog(parent, review)
            if not review.count:
                finish()
                window.setAttribute(Qt.WA_DeleteOnClose)
                window.show()
                return
            accepted = window.exec() == QDialog.Accepted
            approved = window.allow_options.isChecked()
        except Exception as error:
            finish()
            QMessageBox.warning(parent, "确认未完成", _upload_error(error) + "\n本次未上传作品。")
            return
        finally:
            if window is not None and review.count:
                window.deleteLater()
        if not accepted or stop.is_set():
            finish()
            return
        progress.setLabelText("正在复核并上传，停止后会先核验当前记录…")
        progress.show()
        try:
            task = run_bg(lambda: review.submit(confirmed=True, allow_new_options=approved, emit=emit),
                          done, owner=parent)
        except Exception:
            task = None
        if task is None:
            done(None, "上传任务未启动，请重试")

    try:
        task = run_bg(lambda: single_upload.review_entries(
            entries, check_only=check_only, single=single, cancel=stop.is_set, emit=emit),
            prepared, owner=parent)
    except Exception:
        task = None
    if task is None:
        prepared(None, "核验任务未启动，请重试")
        return False
    return True
