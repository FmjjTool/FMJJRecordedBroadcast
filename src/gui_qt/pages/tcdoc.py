"""信息获取 · 腾讯文档监控页：浏览量 / 文档成员数 每日自动记录。

与工具箱其它页面保持同一套视觉语言：标题行 + 白卡片 + 表格 +
底部设置行，功能按钮使用统一的线形图标。

功能：
- 文档下拉切换（每个文档独立记录），登录态统一由管理层持有（平台：腾讯文档）
- 立即采集（纯 HTTP 接口），每次采集追加一行并算增量，各自出 Excel
- 校对由顶部按钮打开独立窗口。子页签依次为中间层同步、表格同步、指标历史、修订记录、操作记录、成员名单。
  表格同步内切换本地快照与云端回写，指标历史按需查看采集异常。
- 中间层同步：比对本地已获取与当前表格，列出未上传条目，一键复制 TSV（不自动写入）；
  OpenAPI 凭证由统一管理入口维护（Client-Id / Access-Token / Open-Id）
- 校对：自动定位业务来源，核对字段、规则与目标行后交给中间层；原本地表格兼容和云端编辑保留，
  先预览差异再执行，仅写入已勾选且具备对应业务能力的子表，不删除记录
- 内容 Tab 自动切换：表格类型显示「表格同步」；文档 / AI 文档等显示「正文预览」
  （AI 文档自动抓取全部子页面，支持原文排版预览及 HTML/Markdown/TXT 导出）
- 表格图片字段同步时登记 URL 并增量下载到 图片/，也可手动「采集图片」补采
- 修订记录：纯 HTTP 增量翻页（按上次拉取位置停止，可全量重拉），导出 JSON + Excel
- 操作记录：只读 HTTP 拉取文档的创建 / 保存版本 / 副本 / 导出等记录，导出 JSON + 文本列表
- 成员名单：纯 HTTP 游标翻页，导出 JSON + Excel
- 定时采集：统一在「任务」页面配置计划任务（本页不再内嵌定时设置）
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from threading import Event

from PySide6.QtCore import QEvent, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMenu, QMessageBox, QProgressBar, QPushButton, QSizePolicy,
    QScrollArea, QStackedWidget, QTableWidget, QTableWidgetItem, QTabBar, QTabWidget, QVBoxLayout, QWidget,
)

from gui_qt import table_columns, table_sort
from gui_qt.common import FlowLayout, post_to_main, run_bg, TASKS
from gui_qt.pages.base import BasePage
from gui_qt.pages.tcdoc_bridge import TcDocBridgePanel
from gui_qt.skeleton import LoadingSkeleton
from toolbox import tcdoc as tc_engine
from toolbox.tcdoc import config as tc_cfg, metrics_reader, tables
from toolbox.tcdoc import display_config, preview_content, table_cache
from toolbox.tcdoc.preview_images import BodyPreviewBatch, PreviewBatch, PreviewStopped, cached_body_resources
from gui_qt.tcdoc_image_resources import RasterTextBrowser
from gui_qt.tcdoc_table_view import SheetPageModel, SheetTableView, configure_sheet_columns

DAILY_COLS = [("采集时间", 170), ("浏览量", 110), ("浏览增量", 110),
              ("成员数", 110), ("成员增量", 110), ("已查看人数", 110)]
ISSUE_COLS = [("采集时间", 170), ("状态", 90), ("说明", 420)]

REV_COLS = [("时间", 165), ("版本", 90), ("编辑人", 140), ("修订号", 100), ("类型", 90)]
OPLOG_COLS = [("时间", 165), ("操作人", 140), ("操作", 360), ("链接", 220)]
MEMBER_COLS = [("昵称", 220), ("权限等级", 110), ("账号来源", 100), ("UID", 210),
               ("企业", 160)]


def _cell(text, center=True, tip=""):
    item = QTableWidgetItem(str(text))
    if center:
        item.setTextAlignment(Qt.AlignCenter)
    if tip:
        item.setToolTip(tip)
    return item


def _fmt_delta(value) -> str:
    if value is None:
        return "-"
    return f"+{value}" if value > 0 else str(value)


class _DocDialog(QDialog):
    """添加 / 编辑文档：名称 + 链接，保存前校验并可后续自定义任意文档。"""

    def __init__(self, parent, doc: dict | None = None, exists=()):
        super().__init__(parent)
        self.setWindowTitle("编辑文档" if doc else "添加文档")
        self.setModal(True)
        self.setMinimumWidth(520)
        self._exists = list(exists)      # 已有文档的 (key, url)，用于查重
        self._edit_key = (doc or {}).get("key")
        self.result_doc: dict | None = None

        v = QVBoxLayout(self)
        v.setContentsMargins(16, 14, 16, 14)
        v.setSpacing(6)
        v.addWidget(QLabel("文档名称（显示在列表，并作为报表文件名）"))
        self.name_edit = QLineEdit((doc or {}).get("name", ""))
        self.name_edit.setPlaceholderText("如：封茗囧菌数据汇总库")
        v.addWidget(self.name_edit)
        v.addSpacing(4)
        v.addWidget(QLabel("文档链接"))
        self.url_edit = QLineEdit((doc or {}).get("url", ""))
        self.url_edit.setPlaceholderText("https://docs.qq.com/sheet/文档ID")
        v.addWidget(self.url_edit)
        hint = QLabel("保存后写入配置；同一链接不能重复添加。")
        hint.setStyleSheet("color: #888;")
        v.addWidget(hint)

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        btns.addWidget(cancel)
        ok = QPushButton("保存")
        ok.setStyleSheet("background: #2e7d32; color: white; padding: 5px 18px;")
        ok.clicked.connect(self._submit)
        btns.addWidget(ok)
        v.addLayout(btns)
        self.url_edit.returnPressed.connect(self._submit)
        self.name_edit.setFocus()

    def _submit(self):
        parsed = tc_cfg.parse_url(self.url_edit.text())
        if not parsed:
            QMessageBox.warning(self, "链接格式",
                                "请填写腾讯文档链接，例如：\nhttps://docs.qq.com/sheet/文档ID")
            return
        key, kind, url = parsed
        for other_key, other_url in self._exists:
            same = (other_key == key or other_url == url)
            if same and key != self._edit_key:
                QMessageBox.warning(self, "文档已存在", "该链接已在清单中，无需重复添加。")
                return
        name = self.name_edit.text().strip() or key
        self.result_doc = {"key": key, "name": name, "url": url, "kind": kind}
        self.accept()


class _DocPreviewPanel(QWidget):
    """正文预览页：内容 Tab 在「表格同步」和「正文预览」之间自动切换，
    但正文抓取完全手动（避免进入页面时自动启动浏览器）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._page_owner = parent
        self._doc: dict | None = None
        self._loading = False
        self._loading_key = ""
        self._req = 0
        self._pages: list[dict] = []
        self._full_text = ""
        self._body_receipt = None
        self._body_cache_stamp = ""
        self._summary = ""
        self._html_export_token = None
        self._preview_closed = False
        self._cancel_fetch = Event()
        self._preview_width = 0
        self._preview_resources = {}
        self._pending_body_anchor = ''
        self._image_sizes: dict[str, tuple[int, int]] = {}
        self._image_pixels = {}
        self._resizing_images = False
        self._preview_state = {"batch": None, "alive": True,
                               "fetch": self._cancel_fetch,
                               "pixels": self._image_pixels}
        preview_state = self._preview_state
        def retire_preview(*_):
            preview_state["alive"] = False
            preview_state["fetch"].set()
            preview_state["pixels"].clear()
            if preview_state["batch"] is not None:
                preview_state["batch"].cancel()
        self.destroyed.connect(retire_preview)

        v = QVBoxLayout(self)
        v.setContentsMargins(6, 8, 6, 6)
        v.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        bar.addWidget(QLabel("页面"))
        self.page_combo = QComboBox()
        self.page_combo.setMinimumWidth(220)
        self.page_combo.setEditable(True)
        self.page_combo.setInsertPolicy(QComboBox.NoInsert)
        self.page_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.page_combo.setMinimumContentsLength(8)
        self.page_combo.setToolTip("切换该 AI 文档里的子页面；默认「全部」合并显示")
        self.page_combo.currentIndexChanged.connect(self._on_page_changed)
        self.page_combo.hide()
        bar.addWidget(self.page_combo)
        self.kind_label = QLabel("")
        self.kind_label.setProperty("role", "muted")
        bar.addWidget(self.kind_label)
        bar.addStretch(1)
        self.fetch_btn = QPushButton("抓取正文")
        self.fetch_btn.setProperty("variant", "primary")
        self.fetch_btn.setToolTip("读取全部子页面并下载正文图片，保存后可离线预览")
        self.fetch_btn.clicked.connect(lambda *_: self.load())
        bar.addWidget(self.fetch_btn)
        self.export_btn = QPushButton("导出")
        self.export_btn.setToolTip(
            "导出保留排版与内嵌图片的离线 HTML，或 Markdown / TXT")
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self._export)
        bar.addWidget(self.export_btn)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.setToolTip("取消本次正文与图片抓取，保留已有存档")
        self.cancel_btn.clicked.connect(self._cancel_download)
        self.cancel_btn.hide()
        bar.addWidget(self.cancel_btn)
        v.addLayout(bar)

        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.hide()
        v.addWidget(self.progress)

        self.text_view = RasterTextBrowser()
        self.text_view.setReadOnly(True)
        self.text_view.setOpenLinks(False)
        self.text_view.setOpenExternalLinks(False)
        self.text_view.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.text_view.anchorClicked.connect(self._open_body_image)
        self.text_view.setPlaceholderText("本地暂无正文存档，点「抓取正文」开始")
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(100)
        self._resize_timer.timeout.connect(self._resize_preview_images)
        # A scrollbar can resize the viewport during document layout. Only
        # outer width changes require rebuilding width-specific image HTML.
        self.text_view.installEventFilter(self)
        self._text_stack = QStackedWidget()
        self._text_stack.addWidget(self.text_view)
        self._skeleton = LoadingSkeleton(text="正在读取本地正文…")
        self._text_stack.addWidget(self._skeleton)
        v.addWidget(self._text_stack, 1)

        self.status = _AutoHideLabel(self)
        self.status.setProperty("role", "muted")
        self.status.setTextFormat(Qt.PlainText)
        v.addWidget(self.status)

    # ==================== 文档切换 / 本地存档 ====================

    def set_doc(self, doc: dict | None):
        """切文档：只读本地存档，不自动启动浏览器；抓取必须手动点按钮。"""
        same = bool(not self._preview_closed and self._doc and doc
                    and self._doc.get("key") == doc.get("key"))
        self._preview_closed = False
        if same and (self._pages or self._loading):
            self._doc = dict(doc)
            return
        doc = dict(doc) if doc else None
        from gui_qt.tcdoc_image_resources import close_raster_preview
        close_raster_preview(self)
        self._image_pixels.clear()
        self._preview_resources = {}
        self._pending_body_anchor = ''
        previous = getattr(self, "_preview_batch", None)
        if previous is not None:
            previous.cancel()
        self._cancel_fetch.set()
        self.cancel_btn.hide()
        self.progress.hide()
        self._req += 1
        self._loading = False
        self._loading_key = ""
        self._doc = dict(doc) if doc else None
        self._pages = []
        self._full_text = ""
        self._body_receipt = None
        self._body_cache_stamp = ""
        self._summary = ""
        self._resize_timer.stop()
        self._image_sizes = {}
        self.page_combo.blockSignals(True)
        self.page_combo.clear()
        self.page_combo.blockSignals(False)
        self.page_combo.hide()
        self.export_btn.setEnabled(False)
        self.status.setToolTip("")
        self.text_view.setPlaceholderText("本地暂无正文存档，点「抓取正文」开始")
        self.text_view.clear()
        self._text_stack.setCurrentWidget(self.text_view)
        if not doc:
            self.kind_label.setText("")
            self.fetch_btn.setEnabled(False)
            self.status.setText("尚未配置文档")
            return
        self.kind_label.setText(tc_cfg.kind_label(doc.get("kind")))
        self.fetch_btn.setEnabled(True)
        self.fetch_btn.setText("抓取正文")
        req = self._req
        self._loading = True
        self.fetch_btn.setEnabled(False)
        self._skeleton.setText("正在读取本地正文…")
        self._text_stack.setCurrentWidget(self._skeleton)

        def work():
            from toolbox.tcdoc import body_cache
            def checkpoint():
                if not self._preview_state["alive"] or req != self._req:
                    raise PreviewStopped()
            return body_cache.read(doc["key"], check=checkpoint)

        def done(result, err):
            if (not self._preview_state["alive"] or req != self._req
                    or getattr(self._page_owner, "_closed", False)):
                return
            self._loading = False
            self.fetch_btn.setEnabled(True)
            self._text_stack.setCurrentWidget(self.text_view)
            if err:
                self.status.setText(f"本地正文读取失败：{err}"[:200])
                return
            pages, text, last, tip = (result["pages"], result["text"], result["last"], result["snapshot"])
            if not pages:
                self.status.setText("本地暂无存档")
                return
            self._apply_pages(pages, text,
                              f"本地存档于 {last} · 共 {len(pages)} 篇 · 点「重新抓取」更新", tip,
                              cache_stamp=result["cache_stamp"])

        run_bg(work, done, owner=self._page_owner)

    def load(self):
        if self._loading or not self._doc:
            return
        self._req += 1
        req = self._req
        doc = dict(self._doc)
        key = doc.get("key") or ""
        self._loading = True
        self._loading_key = key
        self._cancel_fetch = Event()
        cancel_fetch = self._cancel_fetch
        self._preview_state["fetch"] = cancel_fetch
        self.fetch_btn.setEnabled(False)
        self.export_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.show()
        self.progress.show()
        self.status.setText("正在抓取正文与图片…")
        self.status.setToolTip("")
        self.text_view.setPlaceholderText("正在抓取正文……")
        self._skeleton.setText("正在抓取正文…")
        self._text_stack.setCurrentWidget(self._skeleton)

        def work():
            return tc_engine.collector.preview(
                doc, on_status=lambda s: post_to_main(self._on_status, s, req),
                is_cancelled=cancel_fetch.is_set)

        def done(result, err):
            if (not self._preview_state["alive"] or req != self._req
                    or getattr(self._page_owner, "_closed", False)):
                return
            self._loading = False
            self._loading_key = ""
            self.cancel_btn.hide()
            self.progress.hide()
            if not self._doc or self._doc.get("key") != key:
                return
            self.fetch_btn.setEnabled(True)
            self.fetch_btn.setText("重新抓取")
            self._text_stack.setCurrentWidget(self.text_view)
            if not err:
                try:
                    from toolbox.tcdoc.body_preview import check_result
                    check_result(result, doc)
                except Exception:  # Late identity/DTO failure must not publish.
                    err = True
            cancelled_result = bool(result and result.get("outcome") == "cancelled")
            if not err and (cancelled_result or cancel_fetch.is_set()):
                count = result.get("saved_pages") if cancelled_result else None
                note = (f"已取消（本轮保存 {count} 篇），已有存档保留" if count is not None else
                        "已取消；本轮保存数量未确认，已提交的本地结果可能保留")
                pages = (result.get("pages") or []) if cancelled_result else []
                if pages:
                    self._apply_pages(pages, result.get("text") or "", note, receipt=result)
                else:
                    self.status.setText(note)
                self.export_btn.setEnabled(bool(self._full_text.strip()))
                return
            if err:
                # A concurrent cancel must not hide identity/protocol/cleanup
                # failure behind a successful cancellation message.
                self.status.setText("本轮抓取失败，当前继续显示原有存档；可查看采集诊断"
                                    if self._pages else "本轮抓取失败，可查看采集诊断")
                if not self._pages:
                    self.text_view.setPlaceholderText("抓取失败，可点「重新抓取」重试")
                self.export_btn.setEnabled(bool(self._full_text.strip()))
                return
            text = result.get("text") or ""
            pages = result.get("pages") or []
            save = result.get("archive") or {}
            if save:
                added, updated, removed = (save.get("added", 0), save.get("updated", 0),
                                           save.get("removed", 0))
                if added or updated or removed:
                    save_note = f" · 已存档 +{added} ~{updated} -{removed}"
                else:
                    save_note = " · 已存档（无变化）"
                if save.get("skipped"):
                    save_note += f" · {save['skipped']} 篇抓取失败，保留旧存档"
                if save.get("complete") is False:
                    save_note += " · 历史页面保留，不自动删除"
                if not save.get("snapshot_saved"):
                    save_note += " · Markdown 快照未能更新"
                if not save.get("version_saved"):
                    save_note += " · 采集版本保存失败，请检查磁盘空间后重新抓取"
            else:
                save_note = " · 自动存档未能确认，请检查可用空间后重新抓取"
            count = f"共 {len(pages)} 篇 · " if len(pages) > 1 else ""
            summary = (f"{count}{len(text)} 字 · "
                       f"{result.get('title') or doc['name']} · "
                       f"{time.strftime('%H:%M:%S')} 抓取{save_note}")
            if "readback" in save.get("error", ""):
                summary += " · 存档读取失败，当前显示本轮预览"
            tip = f"自动存档：{save['artifact']}" if save.get("artifact") else ""
            self._apply_pages(pages, text, summary, tip, receipt=result)

        run_bg(work, done, owner=self._page_owner)

    def _apply_pages(self, pages: list[dict], text: str, summary: str, tooltip: str = "",
                     *, receipt=None, cache_stamp=""):
        if receipt is not None:
            from toolbox.tcdoc.body_preview import check_result
            check_result(receipt, self._doc)
            cache_stamp = receipt.get('cache_stamp') or ''
            check_result(receipt, self._doc)
        self._body_receipt = receipt
        self._body_cache_stamp = cache_stamp
        self._pages = pages
        self._full_text = text
        self._summary = summary + " · " + preview_content.image_summary(pages)
        if (receipt is not None and not cache_stamp
                and preview_content.image_counts(pages)['downloaded']):
            self._summary += ' · 本地图片存档未能核对，请刷新后查看'
        if len(pages) > 1:
            self.page_combo.blockSignals(True)
            self.page_combo.clear()
            self.page_combo.addItem(f"全部（{len(pages)} 篇）", -1)
            for i, item in enumerate(pages):
                indent = "　" * int(item.get("level") or 0)
                self.page_combo.addItem(
                    f"{indent}{item.get('title') or f'第 {i + 1} 篇'}", i)
            self.page_combo.setCurrentIndex(0)
            self.page_combo.blockSignals(False)
            self.page_combo.show()
        else:
            self.page_combo.blockSignals(True)
            self.page_combo.clear()
            self.page_combo.blockSignals(False)
            self.page_combo.hide()
        self._render_current()
        self.text_view.verticalScrollBar().setValue(0)
        self.status.setText(self._summary)
        self.status.setToolTip(tooltip or "")
        self.export_btn.setEnabled(bool(text.strip()))
        self.fetch_btn.setText("重新抓取")

    def set_enabled(self, enabled: bool):
        self.fetch_btn.setEnabled(bool(enabled and self._doc and not self._loading))
        self.export_btn.setEnabled(bool(enabled and self._full_text.strip()))

    def _on_page_changed(self, _index):
        idx = self.page_combo.currentData()
        if idx is None or idx < 0 or idx >= len(self._pages):
            self.status.setText(self._summary)
        else:
            item = self._pages[idx]
            if item.get("error"):
                note = "抓取失败"
            elif not (item.get("text") or "").strip() and not item.get("images"):
                note = "空白页"
            else:
                note = f"{len(item.get('text') or '')} 字"
            self.status.setText(f"第 {idx + 1}/{len(self._pages)} 篇 · {note} · "
                                + preview_content.image_summary([item]))
        self._render_current()
        self.text_view.verticalScrollBar().setValue(0)

    def _on_status(self, text: str, request: int | None = None):
        if (self._preview_state["alive"] and self._loading
                and (request is None or request == self._req)
                and self._loading_key == (self._doc or {}).get("key", "")):
            self.status.setText(f"{text}")

    def _cancel_download(self):
        self._cancel_fetch.set()
        self.cancel_btn.setEnabled(False)
        self.status.setText("正在取消…")

    def _visible_pages(self):
        index = self.page_combo.currentData()
        return ([self._pages[index]] if index is not None and 0 <= index < len(self._pages)
                else self._pages)

    def _body_html(self, pages, *, resources):
        value = preview_content.html_for_pages(
            pages, max_width=max(80, self._preview_width), resources=resources,
            link_pages=self._pages)
        if any(page.get('html') for page in pages):
            from gui_qt.theme import color
            # Source card colors belong to the document. A stable paper canvas
            # keeps their default text readable in either application theme.
            value = value.replace('<body>', '<body style="color:' + color('text', False)
                + ';background-color:' + color('surface', False) + '">', 1)
            value = value.replace('<html>', '<html><head><style>a{color:'
                + color('link', False) + '}</style></head>', 1)
        return value

    def _render_current(self, preserve_scroll=False):
        if (self._preview_closed or not self._preview_state['alive']
                or getattr(self._page_owner, '_closed', False)):
            return
        receipt = self._body_receipt
        cache_stamp = self._body_cache_stamp
        doc = dict(self._doc) if self._doc else None
        if receipt is not None:
            try:
                from toolbox.tcdoc.body_preview import check_result
                check_result(receipt, doc)
            except Exception:
                previous = getattr(self, "_preview_batch", None)
                if previous is not None:
                    previous.cancel()
                return
        if not self._pages:
            from gui_qt.tcdoc_image_resources import close_raster_preview
            close_raster_preview(self)
            self._image_pixels.clear()
            self._image_sizes = {}
            previous = getattr(self, "_preview_batch", None)
            if previous is not None:
                previous.cancel()
            self.text_view.clear()
            return
        pages = self._visible_pages()
        previous = getattr(self, "_preview_batch", None)
        if previous is not None:
            previous.cancel()
        image_count = sum(image.get("status") == "downloaded"
                          for item in pages for image in item.get("images", []))
        if receipt is None:
            batch = BodyPreviewBatch(image_count)
        else:
            class OnlineBodyBatch(BodyPreviewBatch):
                def check(self):
                    super().check()
                    try:
                        check_result(receipt, doc)
                    except Exception:
                        self.cancel()
                        raise
            batch = OnlineBodyBatch(image_count)
        self._preview_batch = batch
        self._preview_state["batch"] = batch
        doc_key = (self._doc or {}).get("key")
        self._image_sizes = {}
        self._image_pixels.clear()
        self._preview_resources = {}
        scrollbar = self.text_view.verticalScrollBar()
        fraction = scrollbar.value() / max(1, scrollbar.maximum())
        self._preview_width = max(80, self.text_view.viewport().width() - 24)
        html = self._body_html(pages, resources={})
        try:
            batch.check()
        except Exception:
            return
        self.text_view.clear()
        self.text_view.setHtml(html)
        if preserve_scroll:
            scrollbar.setValue(round(fraction * scrollbar.maximum()))
        if not cache_stamp or self._html_export_token is not None:
            return

        def work():
            from toolbox.tcdoc.local_access import LocalAccessError
            try:
                batch.check()
                result = cached_body_resources(doc_key, pages, cache_stamp, batch)
                batch.check()
                return result, ""
            except PreviewStopped as exc:
                return {}, exc.reason
            except LocalAccessError as exc:
                return {}, exc.reason if exc.reason in ("changed", "timeout", "resources", "busy") else "read"

        def done(result, error):
            if (getattr(self, "_preview_batch", None) is not batch
                    or batch.cancelled.is_set() or doc_key != (self._doc or {}).get("key")):
                return
            pixels, failure = result if result is not None else ({}, "read")
            if error or failure:
                if failure == "changed":
                    message = "本地图片读取失败：存档已更新，请刷新文档后重试"
                elif failure in ("timeout", "resources", "busy", "cancelled"):
                    message = ("本地图片读取超时，请选择单篇后重试"
                               if failure == "timeout" else
                               "本地图片预览已达额度，请选择单篇后重试"
                               if failure == "resources" else
                               "本地图片读取繁忙，请稍后重试"
                               if failure == "busy" else
                               "本地图片读取已取消")
                else:
                    message = "本地图片读取失败，请选择单篇后重试"
                self.status.setText(message)
                return
            try:
                batch.check()
            except Exception:
                return
            fraction = scrollbar.value() / max(1, scrollbar.maximum())
            try:
                resources = self._register_body_pixels(pages, pixels or {}, batch)
            except Exception:
                return
            html = self._body_html(pages, resources=resources)
            try:
                batch.check()
            except Exception:
                return
            self.text_view.setHtml(html)
            self._preview_resources = resources
            scrollbar.setValue(round(fraction * scrollbar.maximum()))
            if self._pending_body_anchor:
                self.text_view.scrollToAnchor(self._pending_body_anchor)
                self._pending_body_anchor = ''

        run_bg(work, done, owner=self._page_owner)

    def _register_body_pixels(self, pages, pixels, batch, *, check=None):
        """Register originals and width-specific covers from controlled RGBA.

        Rebuilding the document releases its previous crop owners first. No
        compressed image, path or network operation participates in reflow.
        """
        from toolbox.tcdoc.preview_images import crop_body_resource
        checkpoint = batch.check if check is None else check
        checkpoint()
        self.text_view.begin_pixels(batch)
        self._image_sizes = {}
        self._image_pixels = dict(pixels)
        self._preview_state['pixels'] = self._image_pixels
        resources = {}
        for (page_index, image_index), value in pixels.items():
            checkpoint()
            url = f"tcdoc-preview:/{batch.identity}/{page_index}/{image_index}"
            try:
                item = self.text_view.add_pixels(url, value)
            except (ValueError, RuntimeError):
                continue
            resources[(page_index, image_index)] = item
            self._image_sizes[url] = (item['width'], item['height'])
        for page_index, page in enumerate(pages):
            if not page.get('html'):
                continue
            for image_index, layout in preview_content.image_presentations(
                    page['html'], image_count=len(page.get('images') or []), check=checkpoint):
                if layout.get('data-fit') != 'cover' or not layout.get('height'):
                    continue
                value = pixels.get((page_index, image_index))
                resource_key = preview_content.image_resource_key(page_index, image_index, layout)
                if value is None or resource_key in resources:
                    continue
                try:
                    crop = crop_body_resource(value,
                        width=max(1, round(self._preview_width * layout['column_ratio'])),
                        height=int(layout['height']), position=int(layout.get('data-position', '50')),
                        check=checkpoint)
                    url = f"tcdoc-preview:/{batch.identity}/{page_index}/{1000 + len(resources)}"
                    resources[resource_key] = self.text_view.add_pixels(url, crop)
                except (ValueError, RuntimeError):
                    checkpoint()
        checkpoint()
        return resources

    def closeEvent(self, event):
        from gui_qt.tcdoc_image_resources import close_raster_preview
        self._preview_closed = True
        self._req += 1
        self._loading = False
        self._loading_key = ""
        self._cancel_fetch.set()
        close_raster_preview(self)
        batch = self._preview_state["batch"]
        if batch is not None:
            batch.cancel()
        self._resize_timer.stop()
        self._image_pixels.clear()
        self._preview_resources = {}
        self.text_view.clear()
        super().closeEvent(event)

    def _resize_preview_images(self):
        """Reflow registered pixels within their columns without rereading assets."""
        if (self._preview_closed or not self._preview_state['alive']
                or getattr(self._page_owner, '_closed', False)):
            return
        if self._body_receipt is not None:
            try:
                from toolbox.tcdoc.body_preview import check_result
                check_result(self._body_receipt, self._doc)
            except Exception:
                return
        width = max(80, self.text_view.viewport().width() - 24)
        if width == self._preview_width or self._resizing_images:
            return
        batch = getattr(self, '_preview_batch', None)
        if batch is not None and (batch.cancelled.is_set() or batch.stop_reason):
            return
        from toolbox.tcdoc.preview_images import PreviewBatch, PreviewStopped
        local = PreviewBatch()
        request, receipt = self._req, self._body_receipt

        def checkpoint():
            local.check()
            if (self._preview_closed or not self._preview_state['alive']
                    or getattr(self._page_owner, '_closed', False)
                    or self._req != request or self._body_receipt is not receipt
                    or getattr(self, '_preview_batch', None) is not batch
                    or batch is not None and (batch.cancelled.is_set() or batch.stop_reason)):
                raise PreviewStopped('cancelled')
            if receipt is not None:
                from toolbox.tcdoc.body_preview import check_result
                check_result(receipt, self._doc)

        old_width = self._preview_width
        self._preview_width = width
        scrollbar = self.text_view.verticalScrollBar()
        fraction = scrollbar.value() / max(1, scrollbar.maximum())
        cursor = self.text_view.textCursor()
        selection = cursor.anchor(), cursor.position()
        self._resizing_images = True
        complete = False
        published = False
        try:
            checkpoint()
            if self._image_pixels and batch is not None:
                try:
                    self._preview_resources = self._register_body_pixels(
                        self._visible_pages(), self._image_pixels, batch, check=checkpoint)
                except Exception:
                    return
            checkpoint()
            html = self._body_html(self._visible_pages(), resources=self._preview_resources)
            checkpoint()
            published = True
            self.text_view.setHtml(html)
            checkpoint()
            cursor = QTextCursor(self.text_view.document())
            last = max(0, self.text_view.document().characterCount() - 1)
            cursor.setPosition(min(selection[0], last))
            cursor.setPosition(min(selection[1], last), QTextCursor.KeepAnchor)
            self.text_view.setTextCursor(cursor)
            scrollbar.setValue(round(fraction * scrollbar.maximum()))
            checkpoint()
            complete = True
        except Exception:
            if published and getattr(self, '_preview_batch', None) is batch:
                self.text_view.clear()
                self._preview_resources = {}
            return
        finally:
            if not complete:
                self._preview_width = old_width
            self._resizing_images = False

    def _open_body_image(self, url):
        if self._body_receipt is not None:
            try:
                from toolbox.tcdoc.body_preview import check_result
                check_result(self._body_receipt, self._doc)
            except Exception:
                return
        target = url.toString()
        if target.startswith('tcdoc-page:/'):
            resolved = preview_content.page_link_target(self._pages, target.rsplit('/', 1)[1])
            if resolved is None:
                self.status.setText('该引用页面或段落不在当前存档中')
                return
            index, anchor = resolved
            if anchor:
                self._pending_body_anchor = anchor
            selected = self.page_combo.findData(index)
            if selected >= 0:
                self.page_combo.setCurrentIndex(selected)
            if anchor:
                self.text_view.scrollToAnchor(anchor)
            return
        from toolbox.tcdoc.aio_layout import safe_link
        if safe_link(target) == target and target.startswith(('https://', 'http://')):
            QDesktopServices.openUrl(QUrl(target))
            return
        from gui_qt.tcdoc_image_resources import show_raster_preview
        for key, pixels in getattr(self, "_image_pixels", {}).items():
            if url == QUrl(f"tcdoc-original:/{key[0]}/{key[1]}"):
                show_raster_preview(self, pixels)
                return

    def eventFilter(self, obj, event):
        if (obj is self.text_view and event.type() == QEvent.Resize
                and event.size().width() != event.oldSize().width()
                and not self._resizing_images):
            self._resize_timer.start()
        return super().eventFilter(obj, event)

    # ==================== 导出 ====================

    def _online_preview_current(self):
        if self._body_receipt is None:
            return True
        try:
            from toolbox.tcdoc.body_preview import check_result
            check_result(self._body_receipt, self._doc)
        except Exception:
            batch = getattr(self, "_preview_batch", None)
            if batch is not None:
                batch.cancel()
            return False
        return True

    def _export(self):
        """导出当前预览；多篇 AI 文档提供「合并 / 每篇一个文件」两种方式。"""
        if not self._pages or not self._doc or not self._online_preview_current():
            return
        idx = self.page_combo.currentData()
        if len(self._pages) > 1:
            menu = QMenu(self)
            menu.addAction("导出全部（离线 HTML，保留排版）…", self._export_html_all)
            menu.addAction("导出全部（合并为一个文件）…", self._export_merged)
            menu.addAction("导出全部（每篇一个 .md 文件）…", self._export_each_page)
            if idx is not None and 0 <= idx < len(self._pages):
                menu.addAction("仅导出当前篇（离线 HTML）…", self._export_html_current)
                menu.addAction("仅导出当前篇…", self._export_current)
            menu.exec(self.export_btn.mapToGlobal(self.export_btn.rect().bottomLeft()))
        else:
            menu = QMenu(self)
            menu.addAction("导出离线 HTML（保留排版）…", self._export_html_all)
            menu.addAction("导出 Markdown / 文本…", self._export_current)
            menu.exec(self.export_btn.mapToGlobal(self.export_btn.rect().bottomLeft()))

    def _export_html_all(self):
        self._save_html(list(self._pages), self._doc['name'])

    def _export_html_current(self):
        index = self.page_combo.currentData()
        if index is not None and 0 <= index < len(self._pages):
            item = self._pages[index]
            self._save_html([item], f"{self._doc['name']}_{item['title']}")

    def _save_html(self, pages, title):
        if (not pages or not self._doc or self._html_export_token is not None
                or self._preview_closed or not self._preview_state['alive']
                or getattr(self._page_owner, '_closed', False)
                or not self._online_preview_current()):
            return
        title = title[:512]
        from toolbox.tcdoc import body_preview, html_exports, text_exports
        receipt, doc = self._body_receipt, dict(self._doc)
        request, state = self._req, self._preview_state
        cache_stamp = self._body_cache_stamp
        token = object()

        def check():
            if receipt is not None:
                body_preview.check_result(receipt, doc)
            if (self._body_receipt is not receipt or self._doc != doc
                    or self._req != request or self._preview_state is not state
                    or not state['alive'] or self._preview_closed
                    or getattr(self._page_owner, '_closed', False)
                    or self._body_cache_stamp != cache_stamp):
                raise text_exports.TextExportError('当前正文预览已变化，请重新选择正文后导出')

        try:
            default = text_exports.default_export_dir() / (
                tc_cfg.safe_name(title) + time.strftime('_%Y%m%d_%H%M%S.html'))
        except Exception:
            QMessageBox.warning(self, '导出失败', '导出位置不可用，请检查保存位置后重试')
            return
        path, _ = QFileDialog.getSaveFileName(self, '导出离线 HTML', str(default),
                                              '离线 HTML (*.html *.htm)')
        if not path:
            return
        # A native file dialog runs a nested event loop. A different document
        # or another export may have become current before it returns.
        if self._html_export_token is not None:
            return
        try:
            check()
        except Exception:
            return
        if not path.lower().endswith(('.html', '.htm')):
            path += '.html'
        self._html_export_token = token
        from gui_qt.tcdoc_image_resources import close_raster_preview
        close_raster_preview(self)
        batch = getattr(self, '_preview_batch', None)
        if batch is not None:
            batch.cancel()
        self._resize_timer.stop()
        self.text_view.clear()
        self._image_pixels.clear()
        self._image_sizes = {}
        self.text_view.setHtml(self._body_html(self._visible_pages(), resources={}))
        self.export_btn.setEnabled(False)
        self.status.setText('正在生成离线 HTML 与内嵌图片…')

        def work():
            written = False
            try:
                check()
                value = html_exports.document_for_pages(pages, title, doc_key=doc['key'],
                    cache_stamp=cache_stamp, check=check)
                check()
                entries = [(Path(path), value)]
                if receipt is None:
                    text_exports.export_texts(entries, check=check)
                else:
                    body_preview.export_texts(receipt, doc, entries, check=check)
                written = True
                check()
                return {'ok': True, 'written': True}
            except Exception as exc:
                completed = getattr(exc, 'export_completed', 0)
                return {'ok': False, 'written': written or (type(completed) is int and completed > 0)}

        def done(result, error):
            if self._html_export_token is not token:
                return
            self._html_export_token = None
            if (not state['alive'] or self._preview_closed
                    or getattr(self._page_owner, '_closed', False)):
                return
            if self._req != request or self._doc != doc:
                if not self._loading:
                    self.export_btn.setEnabled(bool(self._pages))
                    self._render_current(preserve_scroll=True)
                return
            self.export_btn.setEnabled(bool(self._pages))
            self._render_current(preserve_scroll=True)
            if error or not result or not result.get('ok'):
                self.status.setText('离线 HTML 文件已写入，但最终校验未通过，请核对文件'
                    if result and result.get('written') else
                    '离线 HTML 未完成，请检查存档、保存位置与图片额度后重试')
                return
            self.status.setText(f'已导出离线 HTML：{Path(path).name}')
            self.status.setToolTip(path)

        run_bg(work, done, owner=self._page_owner)

    def _export_current(self):
        idx = self.page_combo.currentData()
        if idx is not None and 0 <= idx < len(self._pages):
            item = self._pages[idx]
            title = item.get("title") or self._doc["name"]
            body = item.get("error") or item.get("text") or "（空白页）"
            name = f"{self._doc['name']}_{title}"
        else:
            title = self._doc["name"]
            body = self._full_text
            name = self._doc["name"]
        self._save_text(name, title, body)

    def _export_merged(self):
        self._save_text(f"{self._doc['name']}_全部", self._doc["name"], self._full_text)

    def _export_each_page(self):
        if not self._online_preview_current():
            return
        from toolbox.tcdoc import body_preview, text_exports
        receipt, doc = self._body_receipt, dict(self._doc)
        request, state = self._req, self._preview_state

        def check():
            if receipt is not None:
                body_preview.check_result(receipt, doc)
            if (self._body_receipt is not receipt or self._doc != doc
                    or self._req != request or self._preview_state is not state
                    or not state["alive"]):
                raise text_exports.TextExportError("当前正文预览已变化，请重新选择正文后导出")

        try:
            default = text_exports.default_export_dir()
        except Exception:  # noqa: BLE001
            QMessageBox.warning(self, "导出失败", "导出位置不可用，请检查保存位置后重试")
            return
        total = len(self._pages) if type(self._pages) is list else 0
        try:
            check()
            if not 1 <= total <= text_exports.MAX_EXPORT_FILES:
                raise text_exports.TextExportError("每次最多导出 2000 篇正文，请缩小范围后重试")
            selected_pages = tuple((item.get("title") or f"第 {i} 篇",
                                    item.get("error") or item.get("text") or "（空白页）")
                                   for i, item in enumerate(self._pages, 1))
            folder = QFileDialog.getExistingDirectory(
                self, "选择导出文件夹", str(default))
            if not folder or not self._online_preview_current():
                return
            check()
            stamp = time.strftime("%Y%m%d_%H%M%S")
            out_dir = Path(folder) / f"{tc_cfg.safe_name(doc['name'])}_正文_{stamp}"
            entries = []
            for i, (title, body) in enumerate(selected_pages, 1):
                check()
                path = out_dir / f"{i:02d}_{tc_cfg.safe_name(title, f'第{i}篇')}.md"
                entries.append((path, self._export_body(title, body, ".md")))
            check()
            if receipt is None:
                text_exports.export_texts(entries, check=check)
            else:
                body_preview.export_texts(receipt, doc, entries, check=check)
        except Exception as exc:  # noqa: BLE001
            completed = getattr(exc, "export_completed", 0)
            message = (str(exc) if isinstance(exc, (text_exports.TextExportError, text_exports.ResourceLimitError))
                       else "保存位置不可写或文件被占用，请检查后重试")
            QMessageBox.warning(self, "导出失败", f"已导出 {completed}/{total} 篇；{message}")
            return
        self.status.setText(f"已导出 {total} 篇到 {out_dir.name}")
        self.status.setToolTip(str(out_dir))

    def _save_text(self, name: str, heading: str, text: str):
        if not self._online_preview_current():
            return
        if not (text or "").strip():
            self.status.setText("当前没有可导出的正文")
            return
        stamp = time.strftime("%Y%m%d_%H%M%S")
        from toolbox.tcdoc import body_preview, text_exports
        receipt, doc = self._body_receipt, dict(self._doc)
        request, state = self._req, self._preview_state

        def check():
            if receipt is not None:
                body_preview.check_result(receipt, doc)
            if (self._body_receipt is not receipt or self._doc != doc
                    or self._req != request or self._preview_state is not state
                    or not state["alive"]):
                raise text_exports.TextExportError("当前正文预览已变化，请重新选择正文后导出")

        try:
            default = text_exports.default_export_dir() / f"{tc_cfg.safe_name(name)}_{stamp}.md"
        except Exception:  # noqa: BLE001
            QMessageBox.warning(self, "导出失败", "导出位置不可用，请检查保存位置后重试")
            return
        path, selected = QFileDialog.getSaveFileName(
            self, "导出正文", str(default), "Markdown (*.md);;文本文件 (*.txt)")
        if not path or not self._online_preview_current():
            return
        if not path.lower().endswith((".md", ".txt")):
            path += ".md" if "Markdown" in (selected or "") else ".txt"
        ext = ".md" if path.lower().endswith(".md") else ".txt"
        try:
            check()
            value = self._export_body(heading, text, ext)
            check()
            entries = [(Path(path), value)]
            if receipt is None:
                text_exports.export_texts(entries, check=check)
            else:
                body_preview.export_texts(receipt, doc, entries, check=check)
        except Exception as exc:  # noqa: BLE001
            message = (str(exc) if isinstance(exc, (text_exports.TextExportError, text_exports.ResourceLimitError))
                       else "保存位置不可写或文件被占用，请检查后重试")
            QMessageBox.warning(self, "导出失败", message)
            return
        self.status.setText(f"已导出：{Path(path).name}")
        self.status.setToolTip(path)

    def _export_body(self, heading: str, text: str, ext: str) -> str:
        url = self._doc.get("url") or ""
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        if ext == ".md":
            return f"# {heading}\n\n> 来源：{url}  \n> 导出时间：{ts}\n\n{text.strip()}\n"
        return f"{heading}\n\n来源：{url}\n导出时间：{ts}\n\n{text.strip()}\n"


class _AutoHideLabel(QLabel):
    """底部状态提示：空文本时隐藏，避免底部预留空白。"""

    def __init__(self, parent=None):
        super().__init__("", parent)
        self.setVisible(False)

    def setText(self, text):  # noqa: N802 - 与 Qt 接口保持一致
        super().setText(text)
        self.setVisible(bool(text))

    def clear(self):  # noqa: N802 - 与 Qt 接口保持一致
        super().clear()
        self.setVisible(False)


class TcDocPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self.docs: list[dict] = []

        self._busy = False
        self._cancel_event = None
        self._ready_done = False
        self._ready_loading = False
        self._page_visible = False
        self._closed = False
        self._loaded_tabs = set()
        self._panels = {}
        self._skeletons = {}
        self._refresh_error_panels = {}
        self._local_requests = {}
        self._local_errors = {}
        self._local_running = set()
        self._data_revision = 0
        self._metric_doc_snapshot = None
        self._metric_summary_request = None
        self._metric_task_request = None
        self._reload_pending = False
        self._reload_doc_key = ""
        self._display_view = None
        self._display_state = "unloaded"
        self._display_request = None
        self._display_running = None
        self._sync_tabs_request = None
        self.mapping_panel = None
        self.proofread_panel = None
        self.proofread_window = None
        self._sheets = []
        self._rev_meta = None
        self._migrate_note = ""
        self._last_reload_at = 0.0
        self._preload_requested = False
        self._preload_indexes = []
        self._version_dialog = None
        self._changes_dialog = None
        self._protection_dialog = None
        self._preload_timer = QTimer(self)
        self._preload_timer.setSingleShot(True)
        self._preload_timer.timeout.connect(self._preload_next_panel)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        # ---------- 顶部卡片：文档切换 + 操作 ----------
        card = QFrame()
        card.setProperty("variant", "card")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(12, 10, 12, 10)
        cv.setSpacing(8)

        header_bar = QWidget(card)
        row = FlowLayout(header_bar, spacing=8, center_items=True)
        self._doc_actions_layout = row
        doc_picker = QWidget(header_bar)
        doc_row = QHBoxLayout(doc_picker)
        doc_row.setContentsMargins(0, 0, 0, 0)
        doc_row.setSpacing(8)
        doc_label = QLabel("文档")
        doc_label.setProperty("role", "caption")
        doc_row.addWidget(doc_label)
        self.doc_combo = QComboBox()
        self.doc_combo.setMinimumWidth(260)
        self.doc_combo.setToolTip("切换文档：每个文档的历史记录、报表互相独立")
        self.doc_combo.currentIndexChanged.connect(self._on_doc_changed)
        doc_row.addWidget(self.doc_combo)
        row.addWidget(doc_picker)
        self.link_btn = QPushButton("打开链接")
        self.link_btn.setToolTip("在浏览器打开当前文档")
        self.link_btn.setVisible(False)
        self.link_btn.clicked.connect(self._open_doc_url)
        row.addWidget(self.link_btn)
        # 数据防护入口按用户要求临时屏蔽；L3 数据防护规则与写入前校验保持不变。
        self.protection_btn = QPushButton("数据防护…")
        self.protection_btn.setToolTip("调整写入前的必填、文本、链接及单批数量规则")
        self.protection_btn.clicked.connect(self._open_data_protection)
        self.protection_btn.setVisible(False)
        row.addWidget(self.protection_btn)
        self.proofread_btn = QPushButton("打开校对…")
        self.proofread_btn.setToolTip("在独立窗口校对来源、字段规则和最终值；可缩放及最大化")
        self.proofread_btn.clicked.connect(lambda *_: self.open_proofread())
        row.addWidget(self.proofread_btn)
        self.maintenance_btn = QPushButton("文档维护")
        self.maintenance_btn.setCheckable(True)
        self.maintenance_btn.setToolTip(
            "展开文档管理、采集版本、本地快照、图片补采与自动维护设置")
        row.addWidget(self.maintenance_btn)
        self.collect_btn = QPushButton("采集指标")
        self.collect_btn.setProperty("variant", "primary")
        self.collect_btn.setToolTip(
            "手动拉取全部文档的浏览量、成员数与已查看浏览人，写入指标历史和报表；不抓取表格内容")
        self.collect_btn.clicked.connect(self._collect)
        row.addWidget(self.collect_btn)
        cv.addWidget(header_bar)

        self.maintenance_panel = QWidget(card)
        maintenance_layout = QVBoxLayout(self.maintenance_panel)
        maintenance_layout.setContentsMargins(0, 0, 0, 0)
        maintenance_layout.setSpacing(8)
        maintenance_actions = QWidget(self.maintenance_panel)
        actions = FlowLayout(maintenance_actions, spacing=8, center_items=True)
        self._maintenance_actions_layout = actions

        self.versions_btn = QPushButton("采集版本")
        self.versions_btn.setToolTip("按采集时间和版本号选择并打开本地历史快照")
        self.versions_btn.clicked.connect(self._open_versions)
        actions.addWidget(self.versions_btn)

        self.sync_btn = QPushButton("更新本地表格快照")
        self.sync_btn.setToolTip(
            "抓取当前文档的表格内容并更新本地快照；不采集浏览量等指标")
        self.sync_btn.clicked.connect(self._sync_tables)
        self.sync_btn.setVisible(False)
        actions.addWidget(self.sync_btn)

        self.images_btn = QPushButton("补采表格图片")
        self.images_btn.setToolTip(
            "为当前文档补采尚未下载的表格图片；已保存图片会自动跳过")
        self.images_btn.clicked.connect(self._collect_images)
        self.images_btn.setVisible(False)
        actions.addWidget(self.images_btn)

        self.dir_btn = QPushButton("打开数据目录")
        self.dir_btn.setToolTip("打开 download/腾讯文档数据/（报表、表格、正文、图片、数据库与日志）")
        self.dir_btn.clicked.connect(self._open_data_dir)
        actions.addWidget(self.dir_btn)
        maintenance_layout.addWidget(maintenance_actions)

        # 文档维护：原「文档管理」页签的添加 / 编辑 / 删除等入口并入顶部面板。
        doc_actions = QWidget(self.maintenance_panel)
        doc_row = FlowLayout(doc_actions, spacing=8, center_items=True)
        self.add_btn = QPushButton("添加文档")
        self.add_btn.setToolTip("添加任意腾讯文档（自定义文档，数量不设上限）")
        self.add_btn.clicked.connect(self._add_doc)
        self.edit_btn = QPushButton("编辑文档")
        self.edit_btn.setToolTip("修改当前所选文档的名称 / 链接")
        self.edit_btn.clicked.connect(lambda *_: self._edit_doc())
        self.del_btn = QPushButton("删除文档")
        self.del_btn.setToolTip("从清单移除当前所选文档（可选同时删除其历史记录）")
        self.del_btn.clicked.connect(lambda *_: self._delete_doc())
        self.probe_btn = QPushButton("生成诊断包")
        self.probe_btn.setToolTip("页面改版导致采集失败时，打开浏览器抓取入口信息存到 调试/")
        self.probe_btn.clicked.connect(self._probe)
        self.rebuild_btn = QPushButton("重建全部报表")
        self.rebuild_btn.setToolTip("按数据库重新生成所有文档的 Excel（历史增量一并重算）")
        self.rebuild_btn.clicked.connect(self._rebuild_reports)
        for btn in (self.add_btn, self.edit_btn, self.del_btn,
                    self.probe_btn, self.rebuild_btn):
            doc_row.addWidget(btn)
        maintenance_layout.addWidget(doc_actions)

        # 自动维护：单独一条浅色带，开关在左、作用范围在右，不再和按钮挤一行
        auto_bar = QFrame()
        auto_bar.setProperty("variant", "subtle")
        auto_row = QHBoxLayout(auto_bar)
        auto_row.setContentsMargins(10, 6, 10, 6)
        auto_row.setSpacing(8)
        self.auto_cb = QCheckBox("自动维护")
        self.auto_cb.setToolTip(
            "开启后定时任务按勾选子表同步，关闭后不同步；计划任务保留，手动采集/更新快照不受影响")
        self.auto_cb.toggled.connect(self._on_auto_toggled)
        auto_row.addWidget(self.auto_cb)
        self.sync_tabs_label = QLabel("")
        self.sync_tabs_label.setProperty("role", "caption")
        self.sync_tabs_label.setWordWrap(True)
        auto_row.addWidget(self.sync_tabs_label, 1)
        self.sync_tabs_btn = QPushButton("选择同步与写入子表…")
        self.sync_tabs_btn.setToolTip(
            "勾选一次用于自动同步和允许写入；取消保留本地数据，后续写入实时拒绝")
        self.sync_tabs_btn.clicked.connect(self._choose_sync_tabs)
        auto_row.addWidget(self.sync_tabs_btn)
        maintenance_layout.addWidget(auto_bar)
        self._refresh_auto_state()

        self.latest_label = QLabel("")
        self.latest_label.setProperty("role", "subtitle")
        self.latest_label.setWordWrap(True)
        maintenance_layout.addWidget(self.latest_label)
        cv.addWidget(self.maintenance_panel)
        self.maintenance_btn.toggled.connect(self.maintenance_panel.setVisible)
        self.maintenance_panel.setVisible(False)
        layout.addWidget(card)

        # ---------- 子页签：中间层同步 → 表格同步 / 历史 ----------
        self.tabs = QTabWidget()
        self.tabs.tabBar().setObjectName("tcdocSections")
        self.tabs.tabBar().setStyleSheet(
            "QTabBar#tcdocSections::tab { background: transparent; color: palette(text);"
            "border: none; border-bottom: 2px solid transparent; padding: 6px 12px; }"
            "QTabBar#tcdocSections::tab:hover { color: palette(link); }"
            "QTabBar#tcdocSections::tab:selected { color: palette(link);"
            "border-bottom-color: palette(highlight); }")
        sections = (
            ("中间层同步", self._build_bridge_panel), ("表格同步", self._build_content_panel),
            ("指标历史", self._build_daily_panel), ("修订记录", self._build_revision_tab),
            ("操作记录", self._build_operation_log_tab),
            ("成员名单", self._build_members_tab),
        )
        self._panel_builders = tuple(builder for _, builder in sections)
        for title, _ in sections:
            stack = QStackedWidget()
            skeleton = LoadingSkeleton(text="正在准备页面…")
            stack.addWidget(skeleton)
            self._skeletons[self.tabs.count()] = skeleton
            self.tabs.addTab(stack, title)
        (self.bridge_tab_index, self.content_tab_index, self.daily_tab_index,
         self.revision_tab_index, self.operation_log_tab_index,
         self.members_tab_index) = range(len(sections))
        self.tabs.currentChanged.connect(self._on_tab_changed)
        layout.addWidget(self.tabs, 1)

        self._display_progress = QProgressBar()
        self._display_progress.setRange(0, 0)
        self._display_progress.setTextVisible(False)
        self._display_progress.setVisible(False)
        layout.addWidget(self._display_progress)

        self.status_label = _AutoHideLabel(self)
        self.status_label.setProperty("role", "caption")
        layout.addWidget(self.status_label)
        # 「取消」不再单独占一行：运行期间原来的按钮直接变成「取消」，
        # 再点一次即请求取消（见 _collect / _sync_tables / _cancel_current）。

    # ==================== 界面拼装辅助 ====================

    def _open_versions(self):
        doc = self.current_doc()
        if not doc:
            self.app.toast("请先选择腾讯文档", "warning")
            return
        from gui_qt.tcdoc_versions import TcDocVersionsDialog
        from shiboken6 import isValid
        dialog = self._version_dialog
        if dialog is None or not isValid(dialog) or dialog._closed:
            dialog = TcDocVersionsDialog(doc, self)
            self._version_dialog = dialog
        elif dialog._doc.get("key") != doc.get("key"):
            # 已打开的旧文档历史保持独立，新的入口只切换到所选文档。
            dialog = TcDocVersionsDialog(doc, self)
            self._version_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _open_changes(self):
        doc = self.current_doc()
        if not doc:
            self.app.toast("请先选择腾讯文档", "warning")
            return
        from gui_qt.tcdoc_changes import TcDocChangesDialog
        from shiboken6 import isValid
        dialog = self._changes_dialog
        if dialog is None or not isValid(dialog) or dialog._doc.get("key") != doc.get("key"):
            dialog = TcDocChangesDialog(doc, self)
            self._changes_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        dialog.refresh()

    def _ensure_panel(self, index):
        if index not in self._panels:
            panel = self._panel_builders[index]()
            try:
                from gui_qt import common, theme
                common.bind_checkbox_toasts(panel)
                theme.adapt(panel)
                self.tabs.widget(index).addWidget(panel)
            except Exception:
                if index == self.bridge_tab_index:
                    self.bridge_panel = None
                panel.deleteLater()
                raise
            self._panels[index] = panel
        return self._panels[index]

    def _show_panel(self, index):
        if index in self._panels:
            self.tabs.widget(index).setCurrentWidget(self._panels[index])

    def _show_refresh_error(self, index, message):
        """同步加载失败也必须退出骨架屏，重试仍走完整刷新流程。"""
        self._loaded_tabs.discard(index)
        error = self._refresh_error_panels.get(index)
        if error is None:
            box = QWidget()
            layout = QVBoxLayout(box)
            layout.addStretch(1)
            label = QLabel()
            label.setWordWrap(True)
            label.setAlignment(Qt.AlignCenter)
            layout.addWidget(label)
            retry = QPushButton("重试")
            retry.setObjectName("tcdocRefreshRetry")
            retry.clicked.connect(lambda _checked=False: self.reload())
            layout.addWidget(retry, alignment=Qt.AlignCenter)
            layout.addStretch(1)
            self.tabs.widget(index).addWidget(box)
            error = self._refresh_error_panels[index] = (box, label)
        error[1].setText(message)
        self.tabs.widget(index).setCurrentWidget(error[0])

    def _defer(self, callback):
        """主线程下一轮执行，并为排队期间保留页面宿主。"""
        TASKS.acquire((self,))

        def invoke():
            try:
                if not self._closed and not self._disposed:
                    callback()
            finally:
                TASKS.release((self,))

        QTimer.singleShot(0, invoke)

    def _load_local(self, index, work, apply, *, show_loading=True):
        """每个页签最多一个读任务，连续刷新只保留最新请求。"""
        request = (self._data_revision, work, apply)
        self._loaded_tabs.discard(index)
        self._local_requests[index] = request
        if show_loading:
            self._skeletons[index].setText("正在读取本地数据…")
            self.tabs.widget(index).setCurrentWidget(self._skeletons[index])
        if index not in self._local_running:
            self._start_local(index, request)

    def _start_local(self, index, request):
        self._local_running.add(index)
        revision, work, apply = request

        def valid():
            return (not self._closed and revision == self._data_revision
                    and self._local_requests.get(index) is request)

        def finish(error=None):
            self._local_running.discard(index)
            latest = self._local_requests.get(index)
            if valid():
                self._local_requests.pop(index, None)
                if error:
                    self._local_error(index, f"显示失败，可刷新重试：{error}")
                else:
                    self._loaded_tabs.add(index)
                    message = self._local_errors.pop(index, "")
                    if message and self.status_label.text() == message:
                        self.status_label.clear()
                self._show_panel(index)
            elif not self._closed and latest is not None and latest is not request:
                self._start_local(index, latest)
            else:
                self._local_requests.pop(index, None)

        def done(result, err):
            if not valid():
                finish()
                return
            if err:
                self._local_requests.pop(index, None)
                self._local_running.discard(index)
                self._show_panel(index)
                self._local_error(index, f"读取失败，可刷新重试：{err}")
                return
            try:
                apply(result, finish, valid)
            except Exception as exc:  # noqa: BLE001 - 失败后保留重试入口
                self._local_requests.pop(index, None)
                self._local_running.discard(index)
                self._show_panel(index)
                self._local_error(index, f"显示失败，可刷新重试：{exc}")

        run_bg(work, done, owner=self)

    def _local_error(self, index, message):
        self._loaded_tabs.discard(index)
        self._local_errors[index] = message[:200]
        self.status_label.setText(message[:200])
        if index == self.daily_tab_index:
            self.metric_notes[self.metric_views.currentIndex()].setText("读取未完成，请重试。")
            self.metric_retries[self.metric_views.currentIndex()].show()
        if index == self.operation_log_tab_index and hasattr(self, "oplog_stack"):
            self.oplog_info.setText("")
            self.oplog_stack.setCurrentWidget(self.oplog_empty)
            self.oplog_empty.setText("读取未完成，请点「抓取操作记录」或切换页签重试。")
        if index == self.content_tab_index and hasattr(self, "_sheet_page_loading"):
            self._sheet_page_loading = False
            self._sheet_view_request = None
            self._update_sheet_paging()

    def _render_table(self, table, rows, make_items, finish, valid, offset=0):
        """分批填充普通表格，把事件循环留给导航、重绘和输入。"""
        if not valid():
            finish()
            return
        table.setRowCount(offset + len(rows))
        position = 0

        def step():
            nonlocal position
            if not valid():
                finish()
                return
            end = time.perf_counter() + 0.006
            table.setUpdatesEnabled(False)
            try:
                while position < len(rows):
                    for column, item in enumerate(make_items(rows[position])):
                        table.setItem(offset + position, column, item)
                    position += 1
                    if time.perf_counter() >= end:
                        break
            except Exception as exc:  # noqa: BLE001 - 分批渲染也要结束加载状态
                finish(exc)
                return
            finally:
                table.setUpdatesEnabled(True)
            if position < len(rows):
                self._defer(step)
            else:
                self._apply_table_sort(table)
                finish()

        self._defer(step)

    def _apply_table_sort(self, table):
        """填充完成后按 sorter 记住的表头状态重排（未点过表头时不做任何事）。"""
        sorter = getattr(table, "_table_sorter", None)
        if table is getattr(self, "table_data", None):
            return  # 表格数据已在共享用例中整表排序后分页，不再次触发读取回调。
        if sorter is not None:
            sorter.apply()

    def _build_bridge_panel(self):
        """直接展示待处理项。云端编辑只在表格同步中按需创建。"""
        wrapper = QWidget(self)
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(6, 8, 6, 6)
        try:
            panel = TcDocBridgePanel(wrapper, self.app, embedded=True, defer_load=True)
            panel.header_widget.setProperty("variant", "toolbar")
            panel.header_widget.layout().setContentsMargins(12, 10, 12, 10)
            layout.addWidget(panel)
        except Exception:
            wrapper.deleteLater()
            raise
        self.bridge_panel = panel
        return wrapper

    def _ensure_cloud_panel(self):
        if self.mapping_panel is not None:
            return self.mapping_panel
        from gui_qt import common, theme
        from gui_qt.pages.tcdoc_mapping import TcDocMappingPanel
        previous = set(self.findChildren(TcDocMappingPanel, options=Qt.FindDirectChildrenOnly))
        try:
            panel = TcDocMappingPanel(self, self.current_doc, embedded=True)
            common.bind_checkbox_toasts(panel)
            theme.adapt(panel)
            self.sheet_stack.addWidget(panel)
            self.sheet_toolbar.addWidget(panel.header_widget, 1)
            panel.header_widget.hide()
        except Exception:
            for child in self.findChildren(TcDocMappingPanel, options=Qt.FindDirectChildrenOnly):
                if child not in previous:
                    child.deleteLater()
            raise
        self.mapping_panel = panel
        return panel

    def _set_sheet_view(self, cloud):
        blocked = self.sheet_views.blockSignals(True)
        self.sheet_views.setCurrentIndex(1 if cloud else 0)
        self.sheet_views.blockSignals(blocked)
        self.sheet_controls.setVisible(not cloud)
        if self.mapping_panel is not None:
            self.mapping_panel.header_widget.setVisible(cloud)
        self.sheet_stack.setCurrentWidget(self.mapping_panel if cloud else self.local_sheet)

    def _select_sheet_view(self, index):
        """切换视图只更新界面，连接、预览、确认沿用回写面板的独立操作。"""
        was_cloud = self.sheet_stack.currentWidget() is self.mapping_panel
        panel = self.mapping_panel
        if self._closed or (panel is not None and (panel._busy or panel._closed)):
            self._set_sheet_view(was_cloud)
            return False
        if index == 1:
            try:
                if not self._can_show_cloud() or not self._ensure_cloud_panel().set_doc(self.current_doc()):
                    self._set_sheet_view(was_cloud)
                    return False
            except Exception:
                logging.getLogger(__name__).exception("腾讯文档云端回写面板加载失败")
                self._set_sheet_view(was_cloud)
                self.app.toast("云端回写面板加载失败，请重新选择云端回写。", "error")
                return False
        self._set_sheet_view(index == 1)
        if index == 0:
            self._refresh_tab(self.content_tab_index)
        return True

    def _can_show_cloud(self):
        from toolbox.tcdoc import table_scope
        doc = self.current_doc() or {}
        return (doc.get("key") == table_scope.DOC_KEY
                and (doc.get("kind") or "").lower() in tables.SYNC_KINDS)

    def _open_data_protection(self):
        if self._closed:
            return
        if self._protection_dialog is None or not self._protection_dialog.isVisible():
            if self._protection_dialog is not None:
                self._protection_dialog.deleteLater()
                self._protection_dialog = None
            try:
                from gui_qt.tcdoc_data_protection import TcDocDataProtectionDialog
                self._protection_dialog = TcDocDataProtectionDialog(self)
            except Exception as exc:
                self.app.toast("打开数据防护失败：" + str(exc), "error")
                return
        self._protection_dialog.show()
        self._protection_dialog.raise_()
        self._protection_dialog.activateWindow()

    def open_proofread(self, target=None, rows=None, evidence=None):
        if self._closed:
            return False
        first_open = self.proofread_window is None
        if first_open:
            from gui_qt.pages.tcdoc_proofread import TcDocProofreadWindow
            self.proofread_window = TcDocProofreadWindow(self)
            self.proofread_panel = self.proofread_window.panel
        panel = self.proofread_panel
        self.proofread_window.present()
        if target is not None:
            return panel.set_context(target, rows or [], evidence=evidence)
        doc = self.current_doc() or {}
        doc_key = str(doc.get("key") or "")
        tab_id = (self._current_tab_id()
                  if doc_key and getattr(self, "_sheet_doc_key", "") == doc_key else "")
        return panel.set_document_context(doc, tab_id=tab_id)


    def open_tcdoc_cloud(self):
        if self._closed:
            return False
        if not self._can_show_cloud():
            self.app.toast("云端回写仅支持封茗囧菌数据汇总库中的授权子表。", "warning")
            return False
        self._ensure_panel(self.content_tab_index)
        if not self._select_sheet_view(1):
            return False
        self.content_stack.setCurrentWidget(self.table_panel)
        show_page = getattr(self.app, "show_page", None)
        if callable(show_page):
            show_page("tcdoc")
        self.tabs.setCurrentIndex(self.content_tab_index)
        self._show_panel(self.content_tab_index)
        if self.proofread_window is not None:
            self.proofread_window.hide()
        return True

    def accept_proofread(self, payload):
        if self._closed:
            return False
        if not isinstance(payload, dict) or payload.get("kind") != "business_upload":
            QMessageBox.information(
                self, "无法交接校对结果", "仅支持从业务上传入口返回本次校对结果；普通校对可查看、测试和保存字段方案。")
            return False
        self._ensure_panel(self.bridge_tab_index)
        if self.mapping_panel is not None and (self.mapping_panel._busy or self.mapping_panel._closed):
            QMessageBox.information(self, "任务进行中", "请等待或取消云端回写任务后再交接。")
            return False
        if self.bridge_panel._targets_loading:
            QMessageBox.information(self, "正在读取表格", "请等表格清单读取完成后再交接。")
            return False
        if not self.bridge_panel.accept_proofread_upload(payload):
            return False
        target_key = (payload.get("target") or {}).get("doc_key")
        doc_index = self.doc_combo.findData(target_key)
        if doc_index >= 0 and doc_index != self.doc_combo.currentIndex():
            blocked = self.doc_combo.blockSignals(True)
            self.doc_combo.setCurrentIndex(doc_index)
            self.doc_combo.blockSignals(blocked)
            self._on_doc_changed(doc_index, refresh_active=False, sync_mapping=False)
        # 交接已锁定本批候选；切回页签不能再触发扫描并作废它。
        self._loaded_tabs.add(self.bridge_tab_index)
        show_page = getattr(self.app, "show_page", None)
        if callable(show_page):
            show_page("tcdoc")
        self.tabs.setCurrentIndex(self.bridge_tab_index)
        self._show_panel(self.bridge_tab_index)
        if self.proofread_window is not None:
            self.proofread_window.hide()
        return True

    def invalidate_proofread_handoff(self, request_id=None):
        if request_id is not None:
            bridge_panel = getattr(self, "bridge_panel", None)
            if bridge_panel is not None:
                bridge_panel.invalidate_proofread_upload(request_id)

    def _build_content_panel(self):
        self.table_panel = self._build_sheet_tab()
        self.preview_panel = _DocPreviewPanel(self)
        self.content_stack = QStackedWidget()
        self.content_stack.addWidget(self.table_panel)
        self.content_stack.addWidget(self.preview_panel)
        return self.content_stack

    def _build_daily_panel(self):
        self.metric_views = QStackedWidget()
        self.metric_notes = []
        self.metric_retries = []
        self._daily_revision = None
        self.table_daily = self._make_table(DAILY_COLS, stretch_all=True, fit_cols=(0,))
        self.table_daily.setToolTip("每次成功采集追加一行，增量相对该文档上一次成功采集")
        self.table_issues = self._make_table(ISSUE_COLS)
        table_columns.configure_table_columns(self.table_issues, stretch=(2,))
        for table, action, index in ((self.table_daily, "查看异常", 1),
                                     (self.table_issues, "返回指标", 0)):
            sorter = table_sort.install(table, skip_columns=())
            sorter.tri_state = True
            # 通用表格第三次点击仅清除排序指示，重新读取以恢复默认顺序。
            table.horizontalHeader().sectionClicked.connect(
                lambda _, order=sorter: self._refresh_tables() if order.col < 0 else None)
            box = QWidget()
            layout = QVBoxLayout(box)
            layout.setContentsMargins(6, 8, 6, 6)
            layout.setSpacing(8)
            layout.addWidget(table, 1)
            footer = QHBoxLayout()
            note = QLabel()
            note.setProperty("role", "caption")
            note.setWordWrap(True)
            self.metric_notes.append(note)
            footer.addWidget(note, 1)
            retry = QPushButton("重试")
            retry.clicked.connect(self._refresh_tables)
            retry.hide()
            self.metric_retries.append(retry)
            footer.addWidget(retry)
            button = QPushButton(action)
            if index:
                button.setToolTip("查看最近 2,000 次采集中的失败记录和补充说明")
            button.clicked.connect(lambda _=False, target=index: self._switch_metrics(target))
            footer.addWidget(button)
            layout.addLayout(footer)
            self.metric_views.addWidget(box)
        return self.metric_views

    def _switch_metrics(self, index):
        self.metric_views.setCurrentIndex(index)
        if index == 0 and self._daily_revision == self._data_revision:
            # 同一文档与刷新批次下，保留原指标表的位置和排序。迟到的异常结果作废。
            tab = self.daily_tab_index
            self._local_requests.pop(tab, None)
            self._loaded_tabs.add(tab)
            message = self._local_errors.pop(tab, "")
            if message and self.status_label.text() == message:
                self.status_label.clear()
            return
        self._refresh_tables()

    def _make_table(self, columns, stretch_all=False, fit_cols=()) -> QTableWidget:
        table = QTableWidget(0, len(columns))
        table.setHorizontalHeaderLabels([c[0] for c in columns])
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        header = table.horizontalHeader()
        for idx, (_name, width) in enumerate(columns):
            table.setColumnWidth(idx, width)
            if idx in fit_cols:
                header.setSectionResizeMode(idx, QHeaderView.ResizeToContents)
            else:
                header.setSectionResizeMode(
                    idx, QHeaderView.Stretch if stretch_all else QHeaderView.Interactive)
        # 列宽均匀铺满（历史记录页数字列多，避免最后一列被拉成一大片空白色块）
        header.setStretchLastSection(not stretch_all)
        return table

    def _build_sheet_tab(self) -> QWidget:
        """表格同步默认显示本地快照，视图切换和对应操作共用一行工具栏。"""
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(8)
        toolbar = QFrame()
        toolbar.setProperty("variant", "toolbar")
        self.sheet_toolbar = QHBoxLayout(toolbar)
        self.sheet_toolbar.setContentsMargins(12, 8, 12, 8)
        self.sheet_toolbar.setSpacing(12)
        self.sheet_views = QTabBar()
        self.sheet_views.setObjectName("tcdocSheetViews")
        self.sheet_views.setAccessibleName("表格同步视图")
        self.sheet_views.setExpanding(False)
        self.sheet_views.setDrawBase(False)
        self.sheet_views.setFocusPolicy(Qt.StrongFocus)
        self.sheet_views.setStyleSheet(
            "QTabBar#tcdocSheetViews { background: palette(alternate-base);"
            "border: 1px solid palette(mid); border-radius: 6px; font-size: 12px; }"
            "QTabBar#tcdocSheetViews::tab { background: transparent;"
            "color: palette(text); border: 1px solid transparent;"
            "border-radius: 4px; padding: 4px 10px; margin: 2px; }"
            "QTabBar#tcdocSheetViews::tab:hover {"
            "background: palette(midlight); color: palette(link); }"
            "QTabBar#tcdocSheetViews::tab:selected { background: palette(base);"
            "color: palette(link); border-color: palette(shadow); }")
        self.sheet_views.addTab("本地快照")
        self.sheet_views.addTab("云端回写")
        self.sheet_views.setVisible(self._can_show_cloud())
        self.sheet_views.currentChanged.connect(self._select_sheet_view)
        self.sheet_toolbar.addWidget(self.sheet_views, 0, Qt.AlignTop)
        self.sheet_controls = QWidget()
        self.sheet_toolbar.addWidget(self.sheet_controls, 1)
        layout.addWidget(toolbar)
        self.sheet_stack = QStackedWidget()
        layout.addWidget(self.sheet_stack, 1)
        self.local_sheet = QWidget()
        self.sheet_stack.addWidget(self.local_sheet)
        v = QVBoxLayout(self.local_sheet)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        bar = QHBoxLayout(self.sheet_controls)
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(8)
        bar.addWidget(QLabel("工作表"))
        self.sheet_combo = QComboBox()
        self.sheet_combo.setMinimumWidth(160)
        self.sheet_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.sheet_combo.setMinimumContentsLength(8)
        self.sheet_combo.setToolTip("按文档标准顺序切换工作表；未采集页会单独标明")
        self.sheet_combo.currentIndexChanged.connect(self._on_sheet_changed)
        bar.addWidget(self.sheet_combo)
        self.sheet_info = QLabel("")
        self.sheet_info.setStyleSheet("color: palette(placeholder-text);")
        self.sheet_info.setWordWrap(True)
        bar.addStretch(1)

        self.prev_btn = QPushButton("上一页")
        self.prev_btn.setToolTip("显示上一页表格记录")
        self.prev_btn.clicked.connect(lambda: self._load_sheet_page(delta=-1))
        self.page_label = QLabel("-/-")
        self.page_label.setAlignment(Qt.AlignCenter)
        self.page_label.setMinimumWidth(66)
        self.next_btn = QPushButton("下一页")
        self.next_btn.setToolTip("显示下一页表格记录")
        self.next_btn.clicked.connect(lambda: self._load_sheet_page(delta=1))

        self._sheet_newest_preference = True
        self.newest_cb = QCheckBox("最新在前")
        self.newest_cb.setChecked(True)
        self.newest_cb.setToolTip(
            "默认按日期倒序（空日期最后），无日期列按原行序倒序；取消勾选恢复原顺序；仅本地预览")
        self.newest_cb.toggled.connect(self._on_newest_changed)
        bar.addWidget(self.newest_cb)
        self.changes_btn = QPushButton("最近变更")
        self.changes_btn.setToolTip("查看当前文档的本地同步检测记录，不读取云端编辑历史")
        self.changes_btn.clicked.connect(self._open_changes)
        bar.addWidget(self.changes_btn)

        self.table_data = SheetTableView()
        self._sheet_model = SheetPageModel(self.table_data)
        self.table_data.setModel(self._sheet_model)
        self.table_data.verticalHeader().setVisible(True)
        self.table_data.verticalHeader().setDefaultSectionSize(26)
        self.table_data.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table_data.setSelectionBehavior(QAbstractItemView.SelectItems)
        self.table_data.setAlternatingRowColors(True)
        self.table_data.setWordWrap(False)
        self.table_data.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self._data_sorter = table_sort.install_callback(
            self.table_data, self._sheet_sort_changed, skip_columns=(), tri_state=True)
        self.table_data.setToolTip("本地存档的表格数据（每次同步按记录逐行比对增量）")
        self._sheet_view_timer = QTimer(self.table_data)
        self._sheet_view_timer.setSingleShot(True)
        self._sheet_view_timer.setInterval(60)
        self._sheet_view_timer.timeout.connect(self._load_sheet_viewport)
        self.table_data.visibleRowsChanged.connect(self._queue_sheet_viewport)
        self.table_data.verticalScrollBar().valueChanged.connect(self._queue_sheet_viewport)

        v.addWidget(self.table_data, 1)
        paging = QHBoxLayout()
        paging.setSpacing(8)
        paging.addWidget(self.sheet_info, 1)
        paging.addWidget(self.prev_btn)
        paging.addWidget(self.page_label)
        paging.addWidget(self.next_btn)
        v.addLayout(paging)

        self.sheet_hint = QLabel("点「同步表格」抓取到本地，图片增量下载到 图片/；"
                                "默认最新在前，取消勾选恢复原顺序。")
        self.sheet_hint.setWordWrap(True)
        self.sheet_hint.setStyleSheet("color: palette(placeholder-text);")
        v.addWidget(self.sheet_hint)

        self._sheet_columns: list[str] = []
        self._sheet_doc_key = ""
        self._sheet_offset = 0
        self._sheet_total = 0
        self._sheet_page_size = 200
        self._sheet_page_loading = False
        self._sheet_view_request = None
        return box

    def _build_revision_tab(self) -> QWidget:
        """修订记录：按上次拉取位置增量，保留同版本不同编辑人。"""
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(6, 8, 6, 6)
        v.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.rev_fetch_btn = QPushButton("拉取修订记录（增量）")
        # 已并入「采集指标」：保留控件与处理函数，仅隐藏，方便回退。
        self.rev_fetch_btn.setVisible(False)
        self.rev_fetch_btn.setStyleSheet("background: #2e7d32; color: white;")
        self.rev_fetch_btn.setToolTip(
            "增量拉取遇已拉取且内容一致的记录停止翻页；同版本不同编辑人全部保留")
        self.rev_fetch_btn.clicked.connect(lambda: self._fetch_revisions(False))
        bar.addWidget(self.rev_fetch_btn)
        self.rev_full_btn = QPushButton("全量重拉")
        self.rev_full_btn.setToolTip(
            "忽略上次拉取位置，翻完全部页面并逐条校验更新（数据怀疑不一致时使用）")
        self.rev_full_btn.clicked.connect(lambda: self._fetch_revisions(True))
        bar.addWidget(self.rev_full_btn)
        self.rev_dir_btn = QPushButton("打开修订记录目录")
        self.rev_dir_btn.clicked.connect(lambda: self._open_dir(tc_cfg.revisions_dir()))
        bar.addWidget(self.rev_dir_btn)
        self.rev_more_btn = QPushButton("加载更多")
        self.rev_more_btn.setToolTip("再加载 2000 条较早的修订记录（滚动到底也会自动加载）")
        self.rev_more_btn.clicked.connect(lambda: self._load_more_revisions())
        bar.addWidget(self.rev_more_btn)
        self.rev_all_btn = QPushButton("全部加载")
        self.rev_all_btn.setToolTip("一次性把本地全部修订记录加载进表格（数据量大时稍慢）")
        self.rev_all_btn.clicked.connect(self._load_all_revisions)
        bar.addWidget(self.rev_all_btn)
        bar.addStretch(1)
        v.addLayout(bar)
        self.rev_info = _AutoHideLabel(self)
        self.rev_info.setStyleSheet("color: #888;")
        self.rev_info.setWordWrap(True)
        v.addWidget(self.rev_info)

        self.rev_table = QTableWidget(0, len(REV_COLS))
        self.rev_table.setHorizontalHeaderLabels([c[0] for c in REV_COLS])
        self.rev_table.verticalHeader().setVisible(False)
        self.rev_table.verticalHeader().setDefaultSectionSize(24)
        self.rev_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.rev_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.rev_table.setAlternatingRowColors(True)
        for idx, (_name, width) in enumerate(REV_COLS):
            self.rev_table.setColumnWidth(idx, width)
        self.rev_table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.Stretch)
        self.rev_table.horizontalHeader().setStretchLastSection(True)
        self._rev_sorter = table_sort.install(self.rev_table, skip_columns=())
        self.rev_table.verticalScrollBar().valueChanged.connect(self._on_rev_scrolled)
        v.addWidget(self.rev_table, 1)

        self._rev_loaded = 0
        self._rev_total = 0
        self._rev_batch = 2000
        self._rev_loading = False

        self.rev_hint = QLabel(
            "「拉取修订记录（增量）」遇已拉取且内容一致的记录停止，"
            "同版本不同编辑人全部保留；重建点「全量重拉」，默认加载最近 2000 条。")
        self.rev_hint.setStyleSheet("color: #888;")
        self.rev_hint.setWordWrap(True)
        v.addWidget(self.rev_hint)
        return box

    def _build_operation_log_tab(self) -> QWidget:
        """操作记录：只读 HTTP 拉取文档的创建 / 保存版本 / 副本 / 导出等记录。"""
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(6, 8, 6, 6)
        v.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.oplog_fetch_btn = QPushButton("抓取操作记录")
        self.oplog_fetch_btn.setProperty("variant", "primary")
        self.oplog_fetch_btn.setToolTip(
            "只读读取该文档的全部操作记录（创建、保存版本、生成副本、导出等），"
            "保存为本地 JSON 与文本列表")
        self.oplog_fetch_btn.clicked.connect(self._fetch_operation_logs)
        bar.addWidget(self.oplog_fetch_btn)
        self.oplog_dir_btn = QPushButton("打开操作记录目录")
        self.oplog_dir_btn.clicked.connect(
            lambda: self._open_dir(tc_cfg.operation_logs_dir()))
        bar.addWidget(self.oplog_dir_btn)
        bar.addStretch(1)
        v.addLayout(bar)
        self.oplog_info = _AutoHideLabel(self)
        self.oplog_info.setProperty("role", "caption")
        self.oplog_info.setWordWrap(True)
        v.addWidget(self.oplog_info)

        self.oplog_stack = QStackedWidget()
        self.oplog_empty = QLabel("还没有本地操作记录，点「抓取操作记录」从腾讯文档只读读取。")
        self.oplog_empty.setProperty("role", "caption")
        self.oplog_empty.setAlignment(Qt.AlignCenter)
        self.oplog_empty.setWordWrap(True)
        self.oplog_empty.setContentsMargins(16, 16, 16, 16)
        self.oplog_table = QTableWidget(0, len(OPLOG_COLS))
        self.oplog_table.setHorizontalHeaderLabels([c[0] for c in OPLOG_COLS])
        self.oplog_table.verticalHeader().setVisible(False)
        self.oplog_table.verticalHeader().setDefaultSectionSize(24)
        self.oplog_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.oplog_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.oplog_table.setAlternatingRowColors(True)
        for idx, (_name, width) in enumerate(OPLOG_COLS):
            self.oplog_table.setColumnWidth(idx, width)
        table_columns.configure_table_columns(
            self.oplog_table, minimums={0: 150, 1: 90, 3: 120}, stretch=(2,))
        self._oplog_sorter = table_sort.install(self.oplog_table, skip_columns=())
        self.oplog_stack.addWidget(self.oplog_empty)
        self.oplog_stack.addWidget(self.oplog_table)
        self.oplog_stack.setCurrentWidget(self.oplog_empty)
        v.addWidget(self.oplog_stack, 1)

        self.oplog_hint = QLabel(
            "只读拉取，不会修改云端文档；结果保存为 JSON 与文本列表（操作记录/），"
            "表格按时间从新到旧排列。")
        self.oplog_hint.setProperty("role", "caption")
        self.oplog_hint.setWordWrap(True)
        v.addWidget(self.oplog_hint)
        return box

    def _build_members_tab(self) -> QWidget:
        """成员名单：文档全部成员 + 权限等级。"""
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(6, 8, 6, 6)
        v.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.mem_fetch_btn = QPushButton("拉取全部成员")
        # 已并入「采集指标」：保留控件与处理函数，仅隐藏，方便回退。
        self.mem_fetch_btn.setVisible(False)
        self.mem_fetch_btn.setStyleSheet("background: #2e7d32; color: white;")
        self.mem_fetch_btn.setToolTip(
            "经 HTTP 游标翻页拉取全部成员（每页 100 条），含昵称/权限/来源/UID，存为 JSON + Excel")
        self.mem_fetch_btn.clicked.connect(self._fetch_members)
        bar.addWidget(self.mem_fetch_btn)
        self.mem_dir_btn = QPushButton("打开成员名单目录")
        self.mem_dir_btn.clicked.connect(lambda: self._open_dir(tc_cfg.members_dir()))
        bar.addWidget(self.mem_dir_btn)
        bar.addStretch(1)
        v.addLayout(bar)
        self.mem_info = _AutoHideLabel(self)
        self.mem_info.setStyleSheet("color: #888;")
        self.mem_info.setWordWrap(True)
        v.addWidget(self.mem_info)

        self.mem_table = QTableWidget(0, len(MEMBER_COLS))
        self.mem_table.setHorizontalHeaderLabels([c[0] for c in MEMBER_COLS])
        self.mem_table.verticalHeader().setVisible(False)
        self.mem_table.verticalHeader().setDefaultSectionSize(24)
        self.mem_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.mem_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.mem_table.setAlternatingRowColors(True)
        for idx, (_name, width) in enumerate(MEMBER_COLS):
            self.mem_table.setColumnWidth(idx, width)
        self.mem_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.Stretch)
        self.mem_table.horizontalHeader().setStretchLastSection(True)
        self._mem_sorter = table_sort.install(self.mem_table, skip_columns=())
        v.addWidget(self.mem_table, 1)

        self.mem_hint = QLabel(
            "接口返回的记录会按 UID 去重（腾讯会重复返回同一成员）；"
            "权限等级：所有者 / 可编辑 / 可查看 等。需要该文档的管理权限。")
        self.mem_hint.setWordWrap(True)
        self.mem_hint.setStyleSheet("color: #888;")
        v.addWidget(self.mem_hint)
        return box

    # ==================== 生命周期 ====================

    def preload_tasks(self):
        return (self._start_preload,)

    def preload_is_pending(self):
        bridge = getattr(self, "bridge_panel", None)
        return bool(self._preload_indexes or self._ready_loading or self._local_running
                    or self._reload_pending or self._display_running is not None
                    or self._display_request is not None or (bridge is not None and
                    (bridge._busy or bridge._targets_loading))
                    or (self.mapping_panel is not None and self.mapping_panel._busy)
                    or (self.proofread_panel is not None and self.proofread_panel._busy))

    def _start_preload(self):
        self._preload_requested = True
        self._preload_indexes = list(range(self.tabs.count()))
        self._ensure_ready()
        self._preload_timer.start(100)

    def _preload_next_panel(self):
        if self._closed or not self._preload_indexes:
            return
        if (self._ready_loading or self._busy or self._reload_pending
                or self._display_running is not None or self._display_request is not None):
            self._preload_timer.start(100)
            return
        if not self._ready_done or self._display_state != "ready":
            self._preload_indexes.clear()
            return
        index = self._preload_indexes.pop(0)
        monitor = getattr(self.app, "performance_monitor", None)
        token = None
        failed = False
        try:
            if monitor is not None:
                try:
                    token = monitor.page_started()
                except Exception:
                    pass
            self._refresh_tab(index)
        except Exception:
            failed = True
            logging.getLogger(__name__).exception("腾讯文档面板预载失败: %s", index)
        finally:
            if monitor is not None:
                try:
                    monitor.page_finished(token, f"tcdoc:{index}", failed, kind="page_preload")
                except Exception:
                    pass
            if self._preload_indexes:
                self._preload_timer.start(100)

    def on_show(self):
        self._page_visible = True
        if self._ready_done:
            if self._display_state != "ready" or time.monotonic() - self._last_reload_at > 30:
                self.reload()
            else:
                self._refresh_active_tab()
        else:
            self._ensure_ready()

    def on_hide(self):
        self._page_visible = False
        self._preload_requested = False
        self._preload_indexes.clear()
        self._preload_timer.stop()
        self._cancel_display_load()

    def shutdown(self):
        self._closed = True
        self._cancel_display_load()
        self._preload_timer.stop()
        self._page_visible = False
        if self.bridge_tab_index in self._panels:
            self.bridge_panel.shutdown()
        if self.mapping_panel is not None:
            self.mapping_panel.shutdown()
        if self.proofread_panel is not None:
            self.proofread_panel.shutdown()
        if self.proofread_window is not None:
            self.proofread_window.hide()

    def _ensure_ready(self):
        """后台建库/迁移，让页面框架先显示；失败时下次进入可重试。"""
        if self._ready_done or self._ready_loading:
            return
        self._ready_loading = True
        self.tabs.setEnabled(False)
        self.doc_combo.setEnabled(False)
        self._set_busy(True, "正在读取本地数据…")

        def work():
            return tc_engine.job.ensure_ready()

        def done(note, err):
            if self._closed or self._disposed:
                return
            self._ready_loading = False
            self._ready_done = not bool(err)
            self.tabs.setEnabled(True)
            self.doc_combo.setEnabled(True)
            self._set_busy(False, f"初始化失败：{err}" if err else "", refresh=False)
            if err:
                self.app.toast(f"初始化失败：{err}"[:120], "error")
                return
            self._migrate_note = note or ""
            if note:
                self.app.toast(note, "info")
            if self._page_visible or self._preload_requested:
                self.reload()
                if self._preload_indexes:
                    self._preload_timer.start(100)

        run_bg(work, done)

    # ==================== 刷新 ====================

    def reload(self, prefer_doc_key=""):
        if prefer_doc_key:
            self._reload_doc_key = prefer_doc_key
        if (not self._ready_done or self._closed or self._reload_pending
                or self._has_business_handoff()):
            return
        self._reload_pending = True
        index = self.tabs.currentIndex()
        if index >= 0:
            self._skeletons[index].setText("正在刷新页面…")
            self.tabs.widget(index).setCurrentWidget(self._skeletons[index])
        self._defer(self._reload_now)

    def _reload_now(self):
        self._reload_pending = False
        if self._closed or self._disposed:
            return
        if self._has_business_handoff():
            self._show_panel(self.tabs.currentIndex())
            return
        self._data_revision += 1
        self._loaded_tabs.clear()
        prefer = self._reload_doc_key
        self._reload_doc_key = ""
        self._reload_docs(prefer, then=self._continue_reload)



    def _has_business_handoff(self) -> bool:
        panel = getattr(self, "bridge_panel", None)
        return panel is not None and panel._proofread_upload is not None

    def _reload_docs(self, prefer_doc_key="", *, then=None):
        self._request_display_config(prefer_doc_key, then=then, update_docs=True)


    # ==================== 自动维护开关 / 子表范围 ====================

    def _continue_reload(self):
        self._last_reload_at = time.monotonic()
        self._refresh_summary()
        self._refresh_content_tab()
        self._refresh_active_tab()


    def _request_display_config(self, prefer_doc_key="", *, then=None, update_docs=False):
        if self._closed or self._disposed:
            return
        previous = self._display_request
        if previous is not None:
            previous["cancel"].set()
        request = {"cancel": Event(), "revision": self._data_revision,
                   "prefer": prefer_doc_key,
                   "selected": (self.current_doc() or {}).get("key", ""),
                   "then": then, "update_docs": update_docs}
        self._display_request = request
        self._display_view = None
        self._display_state = "loading"
        self._refresh_auto_state()
        self.doc_combo.setEnabled(False)
        self._display_progress.setVisible(True)
        self.status_label.setText("正在读取页面设置…")
        if self._display_running is None:
            self._start_display_load(request)


    def _start_display_load(self, request):
        self._display_running = request
        cancel_error = RuntimeError("页面设置读取已取消")
        thread = [None]
        settled = [False]
        poll_lease = [False]

        def check():
            if request["cancel"].is_set():
                raise cancel_error

        def work():
            return display_config.read_display_config(check=check)

        def done(view, err):
            # run_bg can queue its callback immediately before its thread exits.
            # Keep this page's lease and slot until that owned thread is gone.
            if settled[0]:
                return
            if thread[0] is not None and thread[0].is_alive():
                if not poll_lease[0]:
                    TASKS.acquire((self,))
                    poll_lease[0] = True
                QTimer.singleShot(10, lambda: done(view, err))
                return
            settled[0] = True
            try:
                self._display_running = None
                latest = self._display_request
                if latest is not request:
                    if latest is not None and not self._closed and not self._disposed:
                        self._start_display_load(latest)
                    return
                self._display_request = None
                if self._closed or self._disposed:
                    self._display_view = None
                    self._display_state = "unloaded"
                    return
                if (request["cancel"].is_set()
                        or request["revision"] != self._data_revision
                        or not (self._page_visible or self._preload_requested)
                        or self._has_business_handoff()):
                    self._display_view = None
                    self._display_state = "unloaded"
                    self._display_progress.setVisible(False)
                    self._refresh_auto_state()
                    if self.status_label.text() == "正在读取页面设置…":
                        self.status_label.clear()
                    return
                self._display_progress.setVisible(False)
                if err:
                    self._display_view = None
                    self._display_state = "error"
                    self._refresh_auto_state()
                    if self.status_label.text() == "正在读取页面设置…":
                        self.status_label.clear()
                    logging.getLogger(__name__).warning("腾讯文档页面显示设置读取失败")
                    self._show_refresh_error(
                        self.tabs.currentIndex(), "读取页面设置失败，请重试。")
                    return
                try:
                    self._display_view = view
                    self._display_state = "ready"
                    if request["update_docs"]:
                        self._publish_display_docs(view, request)
                    self._refresh_auto_state()
                    self.doc_combo.setEnabled(True)
                    if self.status_label.text() == "正在读取页面设置…":
                        self.status_label.clear()
                    if request["then"] is not None:
                        request["then"]()
                except Exception:
                    logging.getLogger(__name__).exception("腾讯文档页面设置显示失败")
                    self._display_view = None
                    self._display_state = "error"
                    self.doc_combo.setEnabled(False)
                    self._refresh_auto_state()
                    self._show_refresh_error(
                        self.tabs.currentIndex(), "显示页面设置失败，请重试。")
            finally:
                if poll_lease[0]:
                    TASKS.release((self,))

        try:
            thread[0] = run_bg(work, done, owner=self)
            if thread[0] is None:
                done(None, "页面已关闭")
        except Exception:
            done(None, "无法开始读取页面设置")


    def _cancel_display_load(self):
        request = self._display_request
        if request is not None:
            request["cancel"].set()
        running = self._display_running
        if running is not None:
            running["cancel"].set()
        self._display_request = None
        self._display_view = None
        self._display_state = "unloaded"
        self._sync_tabs_request = None
        if not self._disposed:
            self._display_progress.setVisible(False)
            self._refresh_auto_state()
            if self.status_label.text() == "正在读取页面设置…":
                self.status_label.clear()


    def _publish_display_docs(self, view, request):
        self.docs = [dict(doc) for doc in view["docs"]]
        selected = request["prefer"] or request["selected"]
        blocked = self.doc_combo.blockSignals(True)
        try:
            self.doc_combo.clear()
            for doc in self.docs:
                self.doc_combo.addItem(doc["name"], doc["key"])
            index = next((i for i, doc in enumerate(self.docs) if doc["key"] == selected), 0)
            if self.docs:
                self.doc_combo.setCurrentIndex(index)
        finally:
            self.doc_combo.blockSignals(blocked)
        self._sync_mapping_doc()
        if (self.daily_tab_index in self._panels
                and request["selected"] != (self.current_doc() or {}).get("key")):
            self.metric_views.setCurrentIndex(0)

    def _refresh_auto_state(self):
        """Only render a published display snapshot; unknown values cannot save."""
        view = self._display_view if self._display_state == "ready" else None
        ready = view is not None and not self._closed and not self._disposed
        blocked = self.auto_cb.blockSignals(True)
        try:
            self.auto_cb.setTristate(not ready)
            if ready:
                self.auto_cb.setChecked(view["auto"])
            else:
                self.auto_cb.setCheckState(Qt.PartiallyChecked)
        finally:
            self.auto_cb.blockSignals(blocked)
        self.auto_cb.setEnabled(ready)
        doc = self.current_doc() or {}
        key = str(doc.get("key") or "")
        is_table_doc = bool(doc) and (doc.get("kind") or "").lower() in tables.SYNC_KINDS
        self.sync_btn.setVisible(is_table_doc)
        self.images_btn.setVisible(is_table_doc)
        self.sync_btn.setEnabled(is_table_doc and not self._busy)
        self.images_btn.setEnabled(is_table_doc and not self._busy)
        has_range = ready and key in view["selected_tabs"]
        self.sync_tabs_btn.setEnabled(has_range and self._sync_tabs_request is None)
        if not ready:
            self.sync_tabs_label.setText(
                "子表范围：读取中…" if self._display_state == "loading"
                else "子表范围：设置未就绪，请刷新重试")
            return
        if not key:
            self.sync_tabs_label.setText("子表范围：—")
            return
        if not has_range:
            self.sync_tabs_label.setText("子表范围：文档清单已变化，请刷新重试")
            return
        names = view["selected_tabs"][key]
        selection = view["table_selections"][key]
        from toolbox.tcdoc import table_scope
        needs_confirmation = key == table_scope.DOC_KEY and type(selection["value"]) is not dict
        if names is None:
            self.sync_tabs_label.setText("子表范围：全部同步" +
                ("；请保存选择以允许写入" if needs_confirmation else "（仅同步）"))
        else:
            preview = "、".join(names[:4]) + ("…" if len(names) > 4 else "")
            suffix = "；请保存选择以允许写入" if needs_confirmation else ""
            self.sync_tabs_label.setText(f"子表范围：{len(names)} 张（{preview or '全部取消'}）{suffix}")


    def _on_auto_toggled(self, checked):
        if (self._display_state != "ready" or self._display_view is None
                or self._closed or self._disposed or not self._page_visible):
            self._refresh_auto_state()
            return
        try:
            tc_cfg.set_auto_sync_enabled(checked)
        except Exception:
            self._refresh_auto_state()
            self.app.toast("保存自动维护设置失败，请检查设置后重试", "error")
            return
        self._request_display_config()
        if checked:
            self.app.toast("自动维护已开启：定时任务只同步勾选的子表", "success")
        else:
            self.app.toast("自动维护已关闭：定时任务不再同步（计划任务保留）", "info")


    def _choose_sync_tabs(self):
        """Read names in the background; display selection comes from cache."""
        doc = self.current_doc() or {}
        key = str(doc.get("key") or "")
        view = self._display_view
        if (not key or self._closed or self._disposed or not self._page_visible
                or self._display_state != "ready" or view is None
                or key not in view["selected_tabs"] or self._sync_tabs_request is not None):
            return
        revision = self._data_revision
        request = self._sync_tabs_request = object()
        self.sync_tabs_btn.setEnabled(False)

        def done(result, err):
            if (self._closed or self._disposed
                    or self._sync_tabs_request is not request):
                return
            self._sync_tabs_request = None
            self._refresh_auto_state()
            if (not self._page_visible or revision != self._data_revision
                    or self._display_view is not view or self._display_state != "ready"
                    or (self.current_doc() or {}).get("key") != key):
                return
            if err:
                self.app.toast(f"读取子表失败：{err}"[:160], "error")
                return
            sheets = [s for s in result["sheets"]
                      if not s["skipped"] or (s.get("kind") or "").lower() == "grid"]
            self._show_sync_tabs(key, sheets, revision)

        try:
            run_bg(lambda: table_cache.read_overview(key), done, owner=self)
        except Exception:
            done(None, "无法开始读取，请重试")


    def _show_sync_tabs(self, key, sheets, revision):
        view = self._display_view
        if (self._closed or self._disposed or not self._page_visible
                or revision != self._data_revision or self._display_state != "ready"
                or view is None or key not in view["selected_tabs"]
                or (self.current_doc() or {}).get("key") != key):
            return
        if not sheets:
            QMessageBox.information(
                self, "还没有子表数据",
                "本地还没有这本文档的子表快照，请先在「表格同步」里同步一次，再来选择范围。")
            return
        from toolbox.tcdoc import table_scope
        selection = view["table_selections"][key]
        current = selection["value"]
        explicit = type(current) is dict
        checked = ({tab["id"] for tab in current["tabs"]} if explicit else
                   {sheet["tab_id"] for sheet in sheets
                    if current is None or sheet["tab_name"] in current})

        dlg = QDialog(self)
        dlg.setWindowTitle("选择同步与允许写入的子表")
        dlg.setMinimumWidth(460)
        v = QVBoxLayout(dlg)
        tip = QLabel("勾选一次，同时用于同步和相应用途写入（标明仅同步的除外）；上传仍需确认。"
                     "取消勾选保留本地数据，后续写入立即停止。")
        tip.setProperty("role", "caption")
        tip.setWordWrap(True)
        v.addWidget(tip)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        boxes: dict[str, QCheckBox] = {}
        for sheet in sheets:
            tab_id = sheet["tab_id"]
            name = sheet["tab_name"] or tab_id
            scope = ("同步与写入" if key == table_scope.DOC_KEY and tab_id in table_scope.ROW_TAB_IDS else
                     "同步与指定单元格写回" if key == table_scope.DOC_KEY and tab_id == table_scope.DASHBOARD_TAB_ID
                     else "仅同步")
            cb = QCheckBox(f"{name} · {scope}")
            cb.setObjectName("tcdoc_scope_" + tab_id)
            cb.setToolTip(f"表 ID：{tab_id}")
            cb.setChecked(tab_id in checked)
            boxes[tab_id] = cb
            body_layout.addWidget(cb)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(body)
        available = dlg.screen().availableGeometry().height() if dlg.screen() else 800
        body_height = body.sizeHint().height()
        scroll.setMinimumHeight(min(body_height + 4, max(180, available - 230)))
        v.addWidget(scroll)
        row = QHBoxLayout()
        all_btn = QPushButton("全选")
        all_btn.clicked.connect(lambda: [cb.setChecked(True) for cb in boxes.values()])
        row.addWidget(all_btn)
        none_btn = QPushButton("全不选")
        none_btn.clicked.connect(lambda: [cb.setChecked(False) for cb in boxes.values()])
        row.addWidget(none_btn)
        row.addStretch(1)
        cancel = QPushButton("取消")
        cancel.clicked.connect(dlg.reject)
        row.addWidget(cancel)
        ok = QPushButton("保存")
        ok.setProperty("variant", "primary")
        ok.clicked.connect(dlg.accept)
        row.addWidget(ok)
        v.addLayout(row)
        if dlg.exec() != QDialog.Accepted:
            return
        if (self._closed or self._disposed or not self._page_visible
                or revision != self._data_revision or self._display_view is not view
                or self._display_state != "ready"
                or (self.current_doc() or {}).get("key") != key):
            return
        chosen = [{"id": sheet["tab_id"], "name": sheet["tab_name"] or sheet["tab_id"]}
                  for sheet in sheets if boxes[sheet["tab_id"]].isChecked()]
        request = self._sync_tabs_request = object()
        self.sync_tabs_btn.setEnabled(False)

        def saved(result, err):
            if self._closed or self._disposed or self._sync_tabs_request is not request:
                return
            self._sync_tabs_request = None
            if err:
                self._request_display_config()
                self.app.toast("保存失败：子表范围可能已变化，请重新打开选择后重试", "error")
                return
            self._table_scope_changed(key, result)
            self._request_display_config()
            self.app.toast(f"已保存同步与写入范围：{len(chosen)}/{len(sheets)} 张", "success")

        try:
            task = run_bg(lambda: tc_cfg.save_table_selection(
                key, chosen, expected_revision=selection["revision"]), saved, owner=self)
            if task is None:
                saved(None, "任务未启动")
        except Exception:
            saved(None, "任务未启动")


    def _table_scope_changed(self, key, selection):
        """Discard in-flight previews before publishing the new shared selection."""
        self._loaded_tabs.discard(self.bridge_tab_index)
        bridge_panel = getattr(self, "bridge_panel", None)
        if bridge_panel is not None:
            bridge_panel.invalidate_proofread_upload()
            bridge_panel.refresh(reload_targets=True, prefer_doc_key=key)
        if self.proofread_panel is not None:
            self.proofread_panel.table_scope_changed(key, selection)
        if self.mapping_panel is not None:
            self.mapping_panel.table_scope_changed(key)


    def _render_metric_table(self, table, rows, make_items, receipts, finish, valid):
        """Bind every queued chunk to its original read receipts and page request."""
        failure = []
        budget = tables.RenderBudget()
        for receipt in receipts:
            metrics_reader.check_result(receipt)

        def guarded():
            if not valid():
                return False
            try:
                for receipt in receipts:
                    metrics_reader.check_identity(receipt)
                budget.check()
            except Exception as exc:
                failure[:] = [exc]
                return False
            return True

        def complete(error=None):
            error = error or (failure[0] if failure else None)
            if error is not None and valid():
                table.setRowCount(0)
            finish(error)

        def bounded_items(row):
            values = row.values() if isinstance(row, dict) else row
            for value in values:
                budget.step()
                budget.charge(len(str(value).encode("utf-8")))
            return make_items(row)

        self._render_table(table, rows, bounded_items, complete, guarded)

    def _refresh_tables(self):
        """指标按原口径完整读取。仅在查看异常时读取最近一批采集结果。"""
        index = self.daily_tab_index
        view = self.metric_views.currentIndex()
        daily = view == 0
        table = self.table_daily if daily else self.table_issues
        table.setRowCount(0)
        note = self.metric_notes[view]
        self.metric_retries[view].hide()
        if daily:
            self._daily_revision = None
            note.clear()
        else:
            note.setText("正在读取采集结果…")
            self._show_panel(index)
        doc = self.current_doc()
        revision = self._data_revision

        def work():
            data, receipts = [], []
            if not doc:
                return receipts, data, 0
            rows, previous, offset, total = [], None, 0, None
            while True:
                request = self._local_requests.get(index)
                if (self._closed or self._disposed or revision != self._data_revision
                        or request is None or request[1] is not work):
                    raise ValueError("显示请求已变化，完整指标历史未加载")
                # Each facade call owns a distinct native invocation. Never
                # wrap this chain in a shared already-claimed identity scope.
                receipt = metrics_reader.read_rows(
                    doc, "daily" if daily else "snapshots", limit=2000,
                    offset=offset, previous=previous)
                page = metrics_reader.snapshot(receipt)
                metrics_reader.check_result(receipt)
                if total is not None and page["total"] != total:
                    raise ValueError("指标历史已变化，完整记录未加载，请刷新后重试")
                total = page["total"]
                # Whole-display budget: an over-limit chain never becomes a
                # successful truncated history table.
                rows = metrics_reader.bounded_snapshot(rows + page["rows"])
                receipts.append(receipt)
                offset += len(page["rows"])
                if not daily or offset >= total:
                    break
                if not page["rows"]:
                    raise ValueError("指标历史未完整读取，请刷新后重试")
                previous = receipt
            if daily:
                for row in rows:
                    data.append((row["ts"], "-" if row["views"] is None else row["views"],
                                 _fmt_delta(row["views_delta"]),
                                 "-" if row["members"] is None else row["members"],
                                 _fmt_delta(row["members_delta"]),
                                 "-" if row["readers"] is None else row["readers"]))
            else:
                for row in rows:
                    if not row["ok"] or row["message"]:
                        data.append((row["ts"], "有说明" if row["ok"] else "失败",
                                     row["message"] or "未记录失败原因"))
            for receipt in receipts:
                metrics_reader.check_result(receipt)
            return receipts, data, len(rows)

        def items(values):
            return [_cell(value, center=daily or c != 2,
                          tip=str(value) if not daily and c == 2 else "")
                    for c, value in enumerate(values)]

        def apply(result, done, valid):
            receipts, data, count = result

            def finish(error=None):
                if valid() and not error:
                    if daily:
                        self._daily_revision = revision
                        if not data:
                            note.setText("暂无指标记录，可点「采集指标」开始。")
                    elif not count:
                        note.setText("尚无采集记录，可点「采集指标」开始。")
                    elif data:
                        note.setText(f"最近 {count:,} 次采集，有 {len(data):,} 条失败或带说明的记录")
                    else:
                        note.setText(f"最近 {count:,} 次采集没有异常。")
                done(error)

            self._render_metric_table(table, data, items, receipts, finish, valid)

        self._load_local(index, work, apply, show_loading=daily)

    def _refresh_summary(self):
        doc = self.current_doc()
        if not doc:
            self.link_btn.setVisible(False)
            self.latest_label.setText("尚未配置文档，可在「文档维护」里添加")
            return
        url = str(doc.get("url") or "")
        self.link_btn.setVisible(bool(url))
        self.link_btn.setToolTip(f"在浏览器打开：{url}" if url else "当前文档没有链接")
        self.latest_label.setText("正在读取最新记录…")
        revision = self._data_revision
        request = self._metric_summary_request = object()

        def done(receipt, err):
            if (self._closed or revision != self._data_revision
                    or self._metric_summary_request is not request
                    or (self.current_doc() or {}).get("key") != doc["key"]):
                return
            row = None
            if not err:
                try:
                    row = metrics_reader.snapshot(receipt)["view"]["latest"]
                    metrics_reader.check_result(receipt)
                except Exception as exc:
                    err = exc
            if err:
                self.latest_label.setText(f"最新记录读取失败：{err}"[:200])
            elif not row:
                self.latest_label.setText("该文档暂无指标记录，点「采集指标」开始")
            else:
                views = "-" if row["views"] is None else row["views"]
                self.latest_label.setText(
                    f"最新记录 {row['date']} · 浏览量 {views} · 成员 {row['members'] if row['members'] is not None else '-'}"
                    f" · 已查看 {row['readers'] if row['readers'] is not None else '-'}")

        run_bg(lambda: metrics_reader.read_overview(
            [doc], selected_key=doc["key"], daily_limit=0), done, owner=self)

    # ==================== 状态 ====================

    def current_doc(self) -> dict | None:
        if not self.docs:
            return None
        idx = self.doc_combo.currentIndex()
        if 0 <= idx < len(self.docs):
            return self.docs[idx]
        return self.docs[0]

    def _sync_mapping_doc(self):
        """手动选择和重新加载文档清单共用同一套草稿确认。"""
        mapping = self.mapping_panel
        if mapping is None:
            return True
        doc = self.current_doc()
        old_key = (mapping.doc or {}).get("key")
        if old_key == (doc or {}).get("key"):
            return mapping.set_doc(doc)
        if not mapping._busy and mapping.set_doc(doc):
            return True
        if mapping._busy:
            self.app.toast("云端任务进行中，请结束任务后再切换文档。", "warning")
        old_index = self.doc_combo.findData(old_key)
        if old_index < 0:
            # 清单已移除旧文档，保留内存草稿，但不能在新文档中展示旧表。
            self._set_sheet_view(False)
            return True
        blocked = self.doc_combo.blockSignals(True)
        self.doc_combo.setCurrentIndex(old_index)
        self.doc_combo.blockSignals(blocked)
        return False

    def _on_doc_changed(self, _index, *, refresh_active=True, sync_mapping=True):
        invalidate_handoff = False
        if sync_mapping and self._has_business_handoff():
            panel = self.bridge_panel
            target = (panel._proofread_upload.get("payload") or {}).get("target") or {}
            target_key = str(target.get("doc_key") or "")
            if target_key != str((self.current_doc() or {}).get("key") or ""):
                old_index = self.doc_combo.findData(target_key)
                mapping_busy = self.mapping_panel is not None and self.mapping_panel._busy
                if old_index >= 0 and (panel._busy or panel._uploading or mapping_busy):
                    blocked = self.doc_combo.blockSignals(True)
                    self.doc_combo.setCurrentIndex(old_index)
                    self.doc_combo.blockSignals(blocked)
                    QMessageBox.information(
                        self, "任务进行中", "请等待当前校对交接或写入任务结束后再切换文档。")
                    return
                invalidate_handoff = True
        if sync_mapping and not self._sync_mapping_doc():
            return
        if invalidate_handoff:
            # 草稿确认通过后才作废交接，取消切换时继续保留原批次。
            self.bridge_panel.invalidate_proofread_upload()
        self._refresh_auto_state()
        if not self._ready_done:
            return
        self._data_revision += 1
        self._refresh_summary()
        self._refresh_content_tab()
        self._loaded_tabs.clear()
        if self.daily_tab_index in self._panels:
            self.metric_views.setCurrentIndex(0)
        if refresh_active:
            self._refresh_active_tab()

    def _refresh_content_tab(self):
        """内容 Tab 自动切换：表格类型=表格同步，文档类型=正文预览。"""
        doc = self.current_doc()
        syncable = (not doc) or (doc.get("kind") or "").lower() in tables.SYNC_KINDS
        self.tabs.setTabText(self.content_tab_index,
                             "表格同步" if syncable else "正文预览")
        if self.content_tab_index in self._panels:
            can_show_cloud = self._can_show_cloud()
            self.sheet_views.setVisible(can_show_cloud)
            if not can_show_cloud:
                self._set_sheet_view(False)
            self.content_stack.setCurrentWidget(
                self.table_panel if syncable else self.preview_panel)
            if not syncable and self.tabs.currentIndex() == self.content_tab_index:
                self.preview_panel.set_doc(doc)

    def _on_tab_changed(self, index):
        self._refresh_active_tab()

    def _refresh_active_tab(self):
        self._refresh_tab(self.tabs.currentIndex())

    def _refresh_tab(self, index):
        try:
            self._refresh_tab_now(index)
        except Exception:  # noqa: BLE001 - 懒构造及刷新失败必须保留重试入口
            logging.getLogger(__name__).exception("腾讯文档页签加载失败: %s", index)
            self._show_refresh_error(
                index, "页面组件加载失败，请重试；详细原因见运行日志。")

    def _refresh_tab_now(self, index):
        # 采集/拉取期间也要能切页查看：忙碌只限制写入类按钮，不阻止只读浏览。
        # 读取侧已能读 WAL 中的一致快照（见本机只读的 mode=ro 修复）。
        if not self._ready_done:
            return
        if index < 0:
            return
        if index in self._loaded_tabs:
            self._show_panel(index)
            return
        request = self._local_requests.get(index)
        if request is not None and request[0] == self._data_revision:
            return
        self._ensure_panel(index)
        if index == self.bridge_tab_index:
            if not self._has_business_handoff():
                self.bridge_panel.refresh(
                    reload_targets=True, prefer_doc_key=(self.current_doc() or {}).get("key", ""))
            self._show_panel(index)
            self._loaded_tabs.add(index)
        elif index == self.revision_tab_index:
            self._refresh_revisions()
        elif index == self.operation_log_tab_index:
            self._refresh_operation_logs()
        elif index == self.members_tab_index:
            self._refresh_members()

        elif index == self.daily_tab_index:
            self._refresh_tables()
        elif index == self.content_tab_index:
            self._refresh_content_tab()
            doc = self.current_doc()
            if not doc or (doc.get("kind") or "").lower() in tables.SYNC_KINDS:
                if self.sheet_views.currentIndex() == 1:
                    self._show_panel(index)
                else:
                    self._refresh_sheet_tabs()
            else:
                self.preview_panel.set_doc(doc)
                self._show_panel(index)
                self._loaded_tabs.add(index)

    # ==================== 表格同步 ====================

    def _refresh_sheet_tabs(self):
        """按当前文档刷新工作表下拉（含被跳过的非表格页提示）。"""
        doc = dict(self.current_doc() or {}) or None
        same_doc = self._sheet_doc_key == (doc or {}).get("key", "")
        keep = self._current_tab_id() if same_doc else ""
        newest = self._newest_first()
        column = self._data_sorter.col
        sort_column = (self._sheet_columns[column]
                       if same_doc and 0 <= column < len(self._sheet_columns) else "")
        descending = not self._data_sorter.ascending
        chunk_size = self._sheet_chunk_size()

        def work():
            page_size = display_config.read_display_config()["page_size"]
            overview = table_cache.read_overview(doc["key"]) if doc else None
            sheets = overview["sheets"] if overview else []
            first = next((s for s in sheets if not s["skipped"]),
                         sheets[0] if sheets else {})
            sheet = next((s for s in sheets if s["tab_id"] == keep), first)
            names = [item["name"] for item in sheet.get("columns", [])]
            selected_sort = (sort_column if sheet.get("tab_id") == keep
                             and sort_column in names else "")
            data = self._read_sheet_page(
                doc, sheet, 0, min(page_size, chunk_size), newest, selected_sort, descending,
                expected_stamp=overview["cache_stamp"] if overview else "")
            return sheets, data, selected_sort, page_size

        def apply(result, done, valid):
            if not valid():
                done()
                return
            sheets, data, selected_sort, page_size = result
            self._sheet_page_size = page_size
            self._sheets = sheets
            self._sheet_doc_key = (doc or {}).get("key", "")
            self._apply_sheet_tabs(doc, sheets, (data["sheet"] or {}).get("tab_id", ""))
            names = [item["name"] for item in (data["sheet"] or {}).get("columns", [])]
            self._data_sorter.col = names.index(selected_sort) if selected_sort else -1
            self._data_sorter.ascending = not descending if selected_sort else True
            self._apply_sheet_page(data, page_size, done, valid)
            self._data_sorter._update_indicator()

        self._begin_sheet_page(self._sheet_page_size, reset=True)
        self._load_local(self.content_tab_index, work, apply)

    def _apply_sheet_tabs(self, doc, sheets, keep):
        self.sheet_combo.blockSignals(True)
        self.sheet_combo.clear()
        for sheet in sheets:
            detail = "未采集" if sheet["skipped"] else f"{sheet['n_rows']} 行"
            self.sheet_combo.addItem(f"{sheet['tab_name']}（{detail}）",
                                     sheet["tab_id"])
        self.sheet_combo.blockSignals(False)

        skipped = [s for s in sheets if s["skipped"]]
        idx = next((i for i, s in enumerate(sheets) if s["tab_id"] == keep), None)
        if idx is not None:
            self.sheet_combo.blockSignals(True)
            self.sheet_combo.setCurrentIndex(idx)
            self.sheet_combo.blockSignals(False)
        elif sheets:
            first = next((i for i, s in enumerate(sheets) if not s["skipped"]), 0)
            self.sheet_combo.blockSignals(True)
            self.sheet_combo.setCurrentIndex(first)
            self.sheet_combo.blockSignals(False)

        if not doc:
            self.sheet_hint.setText("尚未配置文档")
        elif (doc.get("kind") or "").lower() not in tables.SYNC_KINDS:
            self.sheet_hint.setText("该文档类型没有表格数据，已切换为正文预览")
        elif not sheets:
            self.sheet_hint.setText("该文档还没有本地表格数据，可在「文档维护」更新本地表格快照。")
        elif skipped:
            names = "、".join(s["tab_name"] for s in skipped[:6])
            more = " 等" if len(skipped) > 6 else ""
            self.sheet_hint.setText(f"未采集 {len(skipped)} 个页面：{names}{more}"
                                    "（选中可查看具体状态）")
        else:
            self.sheet_hint.setText("在「文档维护」点「更新本地表格快照」抓取，"
                                    "图片增量下载到 图片/。")
        self._update_sheet_newest(self._current_sheet())

    def _current_tab_id(self) -> str:
        data = self.sheet_combo.currentData()
        return str(data) if data else ""

    def _current_sheet(self) -> dict | None:
        doc, tab_id = self.current_doc(), self._current_tab_id()
        if not doc or not tab_id:
            return None
        return next((s for s in self._sheets if s["tab_id"] == tab_id), None)

    def _newest_first(self, sheet=None) -> bool:
        box = getattr(self, "newest_cb", None)
        preference = getattr(self, "_sheet_newest_preference",
                             bool(box is not None and box.isChecked()))
        return bool(preference and (sheet or {}).get("kind", "").lower() != "grid")

    def _update_sheet_newest(self, sheet):
        grid = (sheet or {}).get("kind", "").lower() == "grid"
        blocked = self.newest_cb.blockSignals(True)
        try:
            self.newest_cb.setChecked(self._newest_first(sheet))
        finally:
            self.newest_cb.blockSignals(blocked)
        self.newest_cb.setEnabled(bool(sheet) and not sheet.get("skipped") and not grid)
        self.newest_cb.setToolTip(
            "普通表格默认按源坐标行序显示；可点击表头排序。" if grid else
            "默认按日期倒序（空日期最后），无日期列按原行序倒序；取消勾选恢复原顺序；仅本地预览")

    def _reset_sheet_sort(self):
        self._data_sorter.col, self._data_sorter.ascending = -1, True
        self._data_sorter._update_indicator()

    def _on_sheet_changed(self, *_args):
        self._update_sheet_newest(self._current_sheet())
        self._reset_sheet_sort()
        self._load_sheet_page(reset=True)

    def _on_newest_changed(self, checked):
        sheet = self._current_sheet()
        if (sheet or {}).get("kind", "").lower() == "grid":
            self._update_sheet_newest(sheet)
            return
        self._sheet_newest_preference = bool(checked)
        self._reset_sheet_sort()
        self._load_sheet_page(reset=True)

    def _sheet_sort_changed(self, *_args):
        self._load_sheet_page(reset=True)

    def _update_sheet_paging(self):
        enabled = not self._sheet_page_loading and not self._busy
        self.prev_btn.setEnabled(enabled and self._sheet_offset > 0)
        self.next_btn.setEnabled(
            enabled and self._sheet_offset + self._sheet_page_size < self._sheet_total)

    def _begin_sheet_page(self, page_size, *, reset=False):
        self._sheet_page_size = page_size
        self._sheet_page_loading = True
        self._sheet_view_request = None
        self._sheet_view_timer.stop()
        if reset:
            # 选择变化立即作废旧表的页码和数据，不等后台首屏返回。
            self._sheet_offset = 0
            self._sheet_total = 0
            self._sheet_model.reset_page(self._sheet_columns, 0, 0)
            self.page_label.setText("-/-")
            self.sheet_info.clear()
        self._update_sheet_paging()

    def _load_sheet_page(self, reset: bool = False, delta: int = 0):
        if delta and (self._sheet_page_loading or self._busy):
            return
        doc = dict(self.current_doc() or {}) or None
        sheet = dict(self._current_sheet() or {})
        old_offset = self._sheet_offset
        newest = self._newest_first(sheet)
        column = self._data_sorter.col
        sort_column = self._sheet_columns[column] if 0 <= column < len(self._sheet_columns) else ""
        descending = not self._data_sorter.ascending
        expected_stamp = (getattr(self, "_sheet_cache_stamp", "")
                          if self._sheet_doc_key == (doc or {}).get("key") else "")
        chunk_size = self._sheet_chunk_size()
        def work():
            page_size = display_config.read_display_config()["page_size"]
            offset = max(0, (0 if reset else old_offset) + delta * page_size)
            data = self._read_sheet_page(
                doc, sheet, offset, min(page_size, chunk_size), newest, sort_column, descending,
                expected_stamp=expected_stamp)
            return data, page_size, offset

        def apply(result, done, valid):
            if not valid():
                done()
                return
            data, page_size, offset = result
            self._sheet_page_size = page_size
            self._apply_sheet_page(data, page_size, done, valid, page_offset=offset)

        self._begin_sheet_page(self._sheet_page_size, reset=reset)
        self._load_local(self.content_tab_index, work, apply)

    @classmethod
    def _read_sheet_page(cls, doc, sheet, offset, page_size, newest=True,
                         sort_column="", descending=False, expected_stamp=""):
        tab_id = sheet.get("tab_id")
        if not doc or not tab_id:
            return {"sheet": {}, "rows": [], "total": 0, "offset": 0,
                    "image_stats": {}, "cache_stamp": ""}
        if sheet.get("skipped"):
            return {"sheet": sheet, "rows": [], "total": 0, "offset": 0,
                    "image_stats": {}, "cache_stamp": expected_stamp}
        newest = bool(newest and (sheet.get("kind") or "").lower() != "grid")
        return table_cache.read_page(doc["key"], tab_id, offset, page_size,
            newest, sort_column, descending, expected_stamp=expected_stamp)

    def _apply_sheet_page(self, data, page_size, done, valid, *, page_offset=0):
        if not valid():
            done()
            return
        sheet, rows, total = data["sheet"], data["rows"], data["total"]
        self._sheet_offset = min(page_offset, max(0, (total - 1) // page_size * page_size))
        image_stats = data["image_stats"]
        self._sheet_cache_stamp = data["cache_stamp"]
        self._sheet_total = total
        if not sheet:
            self._sheet_columns = []
            self._sheet_model.reset_page([], 0, 0)
            self._update_sheet_newest(None)
            self.page_label.setText("-/-")
            self.sheet_info.setText("")
            self._sheet_page_loading = False
            self._update_sheet_paging()
            done()
            return

        names = [c["name"] for c in sheet.get("columns", [])]
        columns_changed = names != self._sheet_columns
        self._sheet_columns = names
        count = min(page_size, max(0, total - self._sheet_offset))
        self._sheet_model.reset_page(names, count, self._sheet_offset)
        self._sheet_model.add_rows(data["offset"], rows)
        self.table_data.scrollToTop()
        if columns_changed:
            configure_sheet_columns(self.table_data)
        pages = max(1, (total + page_size - 1) // page_size)
        current = self._sheet_offset // page_size + 1 if total else 0
        self.page_label.setText(f"第 {current} / {pages} 页")
        stamp = sheet.get("fetched_at") or "-"
        image_note = ""
        if image_stats.get("total"):
            image_note = (f" · 图片 {image_stats.get('done', 0)}/{image_stats['total']}"
                          + (f"（失败 {image_stats['failed']}）"
                             if image_stats.get("failed") else ""))
        if sheet.get("skipped"):
            kind = (sheet.get("kind") or "").lower()
            if kind == "grid":
                self.sheet_info.setText("尚未采集，请更新本地表格快照。")
                self.sheet_hint.setText(
                    f"「{sheet['tab_name']}」目前只有页面目录记录，尚未采集到单元格内容。")
            else:
                label = {"dashboard": "图表页", "smartcanvas": "文章页"}.get(kind, "此类型页面")
                self.sheet_info.setText(f"未采集：{label}内容暂不支持同步。")
                self.sheet_hint.setText(
                    f"「{sheet['tab_name']}」只有页面目录记录，没有采集到正文；可点顶部「打开链接」查看原文。")
        else:
            self.sheet_info.setText(
                f"{len(names)} 列 · {total} 行{image_note} · 同步于 {stamp}")
            self.sheet_hint.setText("按可视行读取，滚动后继续加载；排序作用于整张工作表。")
        self._update_sheet_newest(sheet)
        self._sheet_page_loading = False
        self._update_sheet_paging()
        done()
        self._queue_sheet_viewport()

    def _sheet_chunk_size(self):
        height = max(1, self.table_data.viewport().height())
        row_height = max(1, self.table_data.verticalHeader().defaultSectionSize())
        return min(200, max(1, (height + row_height - 1) // row_height + 1))

    def _queue_sheet_viewport(self, *_args):
        if hasattr(self, "_sheet_view_timer"):
            self._sheet_view_timer.start()

    def _load_sheet_viewport(self):
        """只补读当前视口缺失的行；列宽采样不触发数据读取。"""
        if (self._closed or self._disposed or self._sheet_page_loading
                or not self.table_data.isVisible() or not self._sheet_model.count):
            return
        first = max(0, self.table_data.rowAt(0))
        count = min(self._sheet_chunk_size(), self._sheet_model.count - first)
        if all(row in self._sheet_model.rows for row in range(first, first + count)):
            return
        offset = self._sheet_offset + first
        stamp = self._sheet_cache_stamp
        request = (offset, count, stamp)
        if self._sheet_view_request == request:
            return
        self._sheet_view_request = request
        doc = dict(self.current_doc() or {}) or None
        sheet = dict(self._current_sheet() or {})
        column = self._data_sorter.col
        sort_column = self._sheet_columns[column] if 0 <= column < len(self._sheet_columns) else ""
        newest, descending = self._newest_first(sheet), not self._data_sorter.ascending

        def work():
            return self._read_sheet_page(doc, sheet, offset, count, newest, sort_column,
                                         descending, expected_stamp=stamp)

        def apply(data, done, valid):
            if valid():
                self._sheet_model.add_rows(data["offset"], data["rows"])
                self._sheet_view_request = None
            done()
            self._queue_sheet_viewport()

        self._load_local(self.content_tab_index, work, apply, show_loading=False)

    def _sync_tables(self):
        if self._busy:
            self._cancel_current()
            return
        doc = self.current_doc()
        if not doc:
            self.app.toast("请先添加腾讯文档", "warning")
            return
        if (doc.get("kind") or "").lower() not in tables.SYNC_KINDS:
            self.app.toast("只有「表格 / 智能表格」类型能同步数据；文档类型请看「正文预览」",
                           "warning")
            return
        cancel = threading.Event()
        self._cancel_event = cancel
        self._set_busy(True, "正在更新本地表格快照……")
        self.sync_btn.setText("取消")
        self.sync_btn.setEnabled(True)

        def work():
            return tc_engine.job.sync_tables(
                [doc], on_status=lambda s: post_to_main(self.status_label.setText, f"{s}"),
                cancel=cancel.is_set)

        def done(results, err):
            self._cancel_event = None
            self._set_busy(False)
            if err:
                if cancel.is_set():
                    self.status_label.setText("已取消同步（已完成的部分保留）")
                    self.app.toast("已取消同步", "info")
                    return
                self.status_label.setText(f"表格同步失败：{err}"[:200])
                self.app.toast(f"同步失败：{err}"[:120], "error")
                return
            self._refresh_sheet_tabs()
            item = results[0] if results else {}
            if not item.get("ok"):
                message = item.get("error") or item.get("tables_error") or "未知错误"
                self.status_label.setText(f"表格同步失败：{message}"[:200])
                QMessageBox.warning(self, "同步失败", message)
                return
            if item.get("tables_error"):
                self.status_label.setText(str(item["tables_error"])[:200])
                self.app.toast(item["tables_error"][:120], "warning")
                return
            warnings = []
            if item.get("version_error"):
                warnings.append(str(item["version_error"]))
            if item.get("tables_partial"):
                warnings.append(f"本次未拉全：{item['tables_partial']}，旧数据已保留")
            if item.get("tabs_skipped"):
                warnings.append(f"另有 {item['tabs_skipped']} 张表未同步")
            if item.get("tables_excel_error"):
                warnings.append(str(item["tables_excel_error"]))
            elif not item.get("tables_unchanged") and not item.get("tables_excel"):
                warnings.append("本次未确认 Excel 导出成功，请重试")
            if warnings:
                message = "表格快照未完整更新：" + "；".join(warnings)
                self.status_label.setText(message)
                self.app.toast(message[:160], "warning")
                self._refresh_bridge_hint()
                return
            if item.get("tables_unchanged"):
                image_stats = item.get("images") or {}
                note = (f"，补采图片 {image_stats['downloaded']} 张"
                        if image_stats.get("downloaded") else "")
                if item.get("images_error") or image_stats.get("failed"):
                    message = ("文档未变化，补采图片未完整完成："
                               + (str(item["images_error"]) if item.get("images_error")
                                  else f"失败 {image_stats['failed']} 张"))
                    self.status_label.setText(message)
                    self.app.toast(message[:160], "warning")
                    self._refresh_bridge_hint()
                    return
                self.status_label.setText(f"文档未变化，已跳过同步{note}（rev 未变）")
                self.app.toast(f"文档未变化，已跳过同步{note}", "info")
                self._refresh_bridge_hint()
                return
            added = sum(t["added"] for t in item.get("tables_delta") or [])
            updated = sum(t["updated"] for t in item.get("tables_delta") or [])
            removed = sum(t["removed"] for t in item.get("tables_delta") or [])
            image_stats = item.get("images") or {}
            image_note = ""
            if image_stats.get("total"):
                image_note = (f"　图片 {image_stats.get('downloaded', 0)} 张新增"
                              f"/共 {image_stats['total']} 张")
                if image_stats.get("failed"):
                    image_note += f"（失败 {image_stats['failed']}）"
            self.status_label.setText(
                f"表格数据同步完成：{len(item.get('tables_delta') or [])} 张表 / "
                f"{item.get('tables_rows', 0)} 行　新增 {added}　修改 {updated}　删除 {removed}"
                f"{image_note}　Excel 已更新到 表格数据/")
            if item.get("images_error"):
                self.status_label.setText(
                    self.status_label.text() + f"　{item['images_error']}")
            image_warning = bool(item.get("images_error") or image_stats.get("failed"))
            self.app.toast(f"表格数据同步完成：+{added} ~{updated} -{removed}"
                           + (f"，图片 +{image_stats.get('downloaded', 0)}"
                              if image_stats.get("downloaded") else "")
                           + ("，部分图片未采集成功" if image_warning else ""),
                           "warning" if image_warning else "success")
            self._refresh_bridge_hint()

        run_bg(work, done)

    def _refresh_bridge_hint(self):
        """表格同步完成后，在底部提示本地还有多少行尚未上传。"""
        doc = self.current_doc()
        if not doc:
            return
        from gui_qt import common
        collected = list(common.COLLECTED)  # 主线程快照，避免采集线程并发追加

        def work():
            from toolbox.tcdoc import bridge
            return bridge.default_pending_count(doc.get("key"), collected=collected)

        def done(count, err):
            if err or count < 0:
                return
            if count:
                self.sheet_hint.setText(
                    f"本地有 {count} 行尚未同步到当前表格 · 在「中间层同步」页签查看并复制")
            else:
                self.sheet_hint.setText(
                    "本地与当前表格已对齐（默认时间范围/账号）·「中间层同步」页签查看明细")

        run_bg(work, done)

    def _collect_images(self):
        """补采本地已同步表格里的图片字段（不重新抓表格）。"""
        if self._busy:
            return
        doc = self.current_doc()
        if not doc:
            self.app.toast("请先添加腾讯文档", "warning")
            return
        self._set_busy(True, "正在采集表格图片……")

        def work():
            return tc_engine.images.download_doc(
                doc["key"], doc["name"],
                on_status=lambda s: post_to_main(self.status_label.setText, f"{s}"))

        def done(result, err):
            self._set_busy(False, refresh=False)
            if err is None:
                try:
                    tc_engine.images.check_download_result(result)
                except Exception as exc:
                    err = exc
            if err:
                self.app.toast(f"图片采集失败：{err}"[:120], "error")
                return
            total = int((result or {}).get("total") or 0)
            downloaded = int((result or {}).get("downloaded") or 0)
            failed = int((result or {}).get("failed") or 0)
            if not total:
                self.status_label.setText("该文档的表格里没有图片字段")
                self.app.toast("该文档的表格里没有图片字段", "info")
                return
            if downloaded:
                message = (f"图片采集完成：共 {total} 张，本次下载 {downloaded} 张"
                           + (f"，失败 {failed} 张" if failed else ""))
            else:
                message = f"图片已是最新：共 {total} 张"
                if failed:
                    message += f"，失败 {failed} 张"
            self.status_label.setText(message + "　（图片/）")
            self.app.toast(message, "warning" if failed else "success")

        run_bg(work, done)

    # ==================== 修订记录 / 成员名单 ====================

    def _refresh_revisions(self):
        self._rev_loaded = 0
        self._rev_total = 0
        self._rev_read_receipt = None
        self.rev_table.setRowCount(0)
        if not self.current_doc():
            self.rev_info.setText("")
            self.rev_more_btn.setEnabled(False)
            self.rev_all_btn.setEnabled(False)
            self._show_panel(self.revision_tab_index)
            self._loaded_tabs.add(self.revision_tab_index)
            return
        self._load_more_revisions(reset=True)

    def _load_more_revisions(self, reset: bool = False, count: int | None = None):
        doc = dict(self.current_doc() or {})
        if not doc:
            return
        if not reset and self._rev_total and self._rev_loaded >= self._rev_total:
            self._update_rev_info()
            return
        limit = min(2000, int(count or self._rev_batch))
        offset = 0 if reset else self._rev_loaded
        previous = None if reset else getattr(self, "_rev_read_receipt", None)
        revision = self._data_revision

        def work():
            from toolbox.tcdoc import history_reader
            return history_reader.read_revisions(doc, limit=limit, offset=offset,
                                                 previous=previous)

        def items(row):
            return (_cell(row["ts"]), _cell(f"第{row['version']}版" if row["version"] else ""),
                    _cell(row["author"], center=False), _cell(row["rev"]), _cell(row["type"]))

        def apply(result, done, valid):
            from toolbox.tcdoc import history_reader
            history_reader.check_result(result)
            data = history_reader.snapshot(result)
            rows = data["rows"]
            self._rev_total, self._rev_meta = data["total"], data["meta"]
            self._rev_read_receipt = result
            failure = [None]

            def read_valid():
                if not valid():
                    return False
                try:
                    history_reader.check_identity(result)
                except Exception as exc:
                    failure[0] = exc
                    return False
                return True

            def rendered(error=None):
                error = error or failure[0]
                continue_all = False
                if valid() and not error:
                    self._rev_loaded = offset + len(rows)
                    self._update_rev_info()
                    continue_all = count is not None and bool(rows) and self._rev_loaded < self._rev_total
                done(error)
                if continue_all:
                    def next_page():
                        if (revision == self._data_revision and self.current_doc() == doc
                                and self._rev_read_receipt is result
                                and self._rev_loaded == offset + len(rows)):
                            self._load_more_revisions(count=self._rev_total - self._rev_loaded)
                    self._defer(next_page)

            self._render_table(self.rev_table, rows, items, rendered, read_valid, offset=offset)

        self._load_local(self.revision_tab_index, work, apply)

    def _on_rev_scrolled(self, value):
        bar = self.rev_table.verticalScrollBar()
        if (self._rev_loading or self.revision_tab_index in self._local_running
                or not self._rev_total):
            return
        if self._rev_loaded >= self._rev_total:
            return
        if bar.maximum() and value >= bar.maximum() - 4:
            self._rev_loading = True
            QTimer.singleShot(0, self._load_next_rev_batch)

    def _load_next_rev_batch(self):
        try:
            self._load_more_revisions()
        finally:
            self._rev_loading = False

    def _load_all_revisions(self):
        if not self._rev_total or self._rev_loaded >= self._rev_total:
            return
        self.setCursor(Qt.WaitCursor)
        try:
            self._load_more_revisions(count=self._rev_total - self._rev_loaded)
        finally:
            self.unsetCursor()

    def _update_rev_info(self):
        doc = self.current_doc()
        if not doc:
            self.rev_info.setText("")
            return
        meta_info = self._rev_meta
        if not meta_info:
            self.rev_info.setText("暂无本地修订记录，点「拉取全部修订记录」")
            self.rev_more_btn.setEnabled(False)
            self.rev_all_btn.setEnabled(False)
            return
        authors = meta_info.get("authors") or []
        names = "、".join(authors[:6]) + (
            f" 等 {len(authors)} 人" if len(authors) > 6 else "")
        note = (f"共 {self._rev_total} 条编辑记录 · {meta_info.get('versions', 0)} 个版本"
                f" · 编辑人：{names or '-'}"
                f" · 已加载 {self._rev_loaded}/{self._rev_total} 条")
        if self._rev_loaded < self._rev_total:
            note += "（滚动到底自动加载）"
        if not meta_info.get("complete", True):
            note += " · 上次未拉全"
        self.rev_info.setText(note)
        more = self._rev_loaded < self._rev_total
        self.rev_more_btn.setEnabled(more)
        self.rev_all_btn.setEnabled(more)

    def _fetch_revisions(self, full: bool = False):
        if self._busy:
            return
        doc = self.current_doc()
        if not doc:
            self.app.toast("请先添加腾讯文档", "warning")
            return
        mode = "全量重拉" if full else "增量拉取"
        self._set_busy(True, f"正在{mode}修订记录……")

        def work():
            from toolbox.tcdoc import history
            return history.fetch_revisions(
                doc, on_status=lambda s: post_to_main(self.status_label.setText, f"{s}"),
                incremental=not full)

        def done(saved, err):
            if err is None:
                from toolbox.tcdoc import history
                try:
                    history.check_result(saved)
                except Exception as exc:
                    err = exc
            self._set_busy(False)
            if err:
                QMessageBox.warning(self, "修订记录拉取失败", str(err))
                self.app.toast(f"拉取失败：{err}"[:120], "error")
                return
            self._refresh_revisions()
            detail = "本次新增"
            if saved.get("incremental"):
                detail += f" {saved.get('added', 0)} 条"
                if saved.get("stopped_at_page"):
                    detail += f"（第 {saved['stopped_at_page']} 页到上次位置）"
            else:
                detail += f" {saved.get('added', 0)} 条 · 全量校验更新 {saved.get('updated', 0)} 条"
            message = (f"修订记录：{saved.get('versions', 0)} 个版本 / "
                       f"{saved.get('total', 0)} 条编辑（{detail}）")
            if saved.get("skipped_export"):
                message += "；内容无变化，未重写导出文件"
            if saved.get("excel_error"):
                message += "；Excel 写入失败（文件可能被占用）"
            self.status_label.setText(message + "　（修订记录/）")
            self.app.toast(message, "warning" if saved.get("excel_error") else "success")

        run_bg(work, done)

    def _refresh_members(self):
        doc = dict(self.current_doc() or {})

        def work():
            if not doc:
                return None
            from toolbox.tcdoc import history_reader
            return history_reader.read_members(doc, limit=5000)

        def items(user):
            return (_cell(user["name"], center=False, tip=user["name"]),
                    _cell(user["role"]), _cell(user["source"]),
                    _cell(user["uid"], center=False, tip=user["uid"]),
                    _cell(user["corp_name"], center=False))

        def apply(result, done, valid):
            from toolbox.tcdoc import history_reader
            if result is None:
                self._update_member_info(0, None)
                self._render_table(self.mem_table, [], items, done, valid)
                return
            history_reader.check_result(result)
            data = history_reader.snapshot(result)
            users, total, meta_info = data["rows"], data["total"], data["meta"]
            failure = [None]

            def read_valid():
                if not valid():
                    return False
                try:
                    history_reader.check_identity(result)
                except Exception as exc:
                    failure[0] = exc
                    return False
                return True

            def rendered(error=None):
                done(error or failure[0])

            self._update_member_info(total, meta_info)
            self._render_table(self.mem_table, users, items, rendered, read_valid)

        self._load_local(self.members_tab_index, work, apply)

    def _update_member_info(self, total, meta_info):
        if not self.current_doc():
            self.mem_info.setText("")
            return
        if not meta_info:
            self.mem_info.setText("暂无本地成员名单，点「拉取全部成员」")
            return
        roles = meta_info.get("roles") or {}
        dist = " · ".join(f"{k} {v}" for k, v in roles.items())
        note = (f"共 {meta_info.get('records', total)} 条记录 / {total} 位成员（去重）")
        if dist:
            note += " · " + dist
        if not meta_info.get("complete", True):
            note += " · 上次未拉全"
        self.mem_info.setText(note)

    def _fetch_members(self):
        if self._busy:
            return
        doc = self.current_doc()
        if not doc:
            self.app.toast("请先添加腾讯文档", "warning")
            return
        self._set_busy(True, "正在拉取全部成员……")

        def work():
            from toolbox.tcdoc import history
            return history.fetch_members(
                doc, on_status=lambda s: post_to_main(self.status_label.setText, f"{s}"))

        def done(saved, err):
            if err is None:
                from toolbox.tcdoc import history
                try:
                    history.check_result(saved)
                except Exception as exc:
                    err = exc
            self._set_busy(False)
            if err:
                QMessageBox.warning(self, "成员名单拉取失败", str(err))
                self.app.toast(f"拉取失败：{err}"[:120], "error")
                return
            self._refresh_members()
            if not saved.get("records"):
                message = "该文档没有返回成员名单（需要文档管理权限）"
                self.status_label.setText(f"{message}")
                self.app.toast(message, "warning")
                return
            message = (f"成员名单：{saved.get('records', 0)} 条记录 / "
                       f"{saved.get('unique', 0)} 位成员（去重，本次新增 {saved.get('added', 0)}）")
            if saved.get("excel_error"):
                message += "；Excel 写入失败（文件可能被占用）"
            self.status_label.setText(message + "　（成员名单/）")
            self.app.toast(message, "warning" if saved.get("excel_error") else "success")

        run_bg(work, done)

    def _refresh_operation_logs(self):
        doc = dict(self.current_doc() or {})

        def work():
            if not doc:
                return None
            from toolbox.tcdoc import operation_log_service
            return operation_log_service.read_local(doc)

        def items(row):
            url = str(row.get("url") or "")
            text = str(row.get("text") or "")
            creator = str(row.get("creator_name") or "")
            tips = [text]
            if row.get("alias"):
                tips.append(f"版本：{row['alias']}")
            if row.get("file_type"):
                tips.append(f"文件类型：{row['file_type']}")
            if row.get("record_type"):
                tips.append(f"记录类型：{row['record_type']}")
            tip = "\n".join(tips)
            return (_cell(row.get("time_text", "")),
                    _cell(creator or "（未知）", center=False, tip=creator),
                    _cell(text, center=False, tip=tip),
                    _cell(url, center=False, tip=url))

        def apply(result, done, valid):
            if not valid():
                done()
                return
            if not doc:
                self.oplog_table.setRowCount(0)
                self._update_operation_log_info(None, [], 0)
                self.oplog_empty.setText("还没有本地操作记录，点「抓取操作记录」从腾讯文档只读读取。")
                self.oplog_stack.setCurrentWidget(self.oplog_empty)
                done()
                return
            if not result:
                self.oplog_table.setRowCount(0)
                self._update_operation_log_info(None, [], 0)
                self.oplog_empty.setText("还没有本地操作记录，点「抓取操作记录」从腾讯文档只读读取。")
                self.oplog_stack.setCurrentWidget(self.oplog_empty)
                self._render_table(self.oplog_table, [], items, lambda error=None: done(error), valid)
                return
            records = list(result.get("records") or [])
            total = int(result.get("total", len(records)))
            meta_info = result.get("meta")
            self.oplog_table.setRowCount(0)
            self._update_operation_log_info(meta_info, records, total)

            def rendered(error=None):
                if error is None and valid():
                    if records:
                        self.oplog_stack.setCurrentWidget(self.oplog_table)
                    else:
                        self.oplog_empty.setText(
                            "这个文档没有返回操作记录（上次抓取成功）。"
                            if meta_info else
                            "还没有本地操作记录，点「抓取操作记录」从腾讯文档只读读取。")
                        self.oplog_stack.setCurrentWidget(self.oplog_empty)
                done(error)

            if records:
                self.oplog_stack.setCurrentWidget(self.oplog_table)
            self._render_table(self.oplog_table, records, items, rendered, valid)

        self._load_local(self.operation_log_tab_index, work, apply)

    def _update_operation_log_info(self, meta_info, rows, total):
        if not self.current_doc():
            self.oplog_info.setText("")
            return
        if not meta_info:
            self.oplog_info.setText("")
            return
        count = meta_info.get("record_count", total)
        note = f"共 {count} 条操作记录"
        if meta_info.get("time_min") or meta_info.get("time_max"):
            note += (f" · {meta_info.get('time_min') or '-'} ~ "
                     f"{meta_info.get('time_max') or '-'}")
        if meta_info.get("fetched_at"):
            note += f" · 拉取于 {meta_info.get('fetched_at')}"
        if len(rows) < total:
            note += f" · 已显示最近 {len(rows)}/{total} 条"
        if not meta_info.get("complete", True):
            note += " · 上次未拉全"
        self.oplog_info.setText(note)

    def _fetch_operation_logs(self):
        if self._busy:
            return
        doc = self.current_doc()
        if not doc:
            self.app.toast("请先添加腾讯文档", "warning")
            return
        self._set_busy(True, "正在抓取操作记录……")

        def work():
            from toolbox.tcdoc import operation_log_service
            return operation_log_service.fetch_operation_log(
                doc, on_status=lambda s: post_to_main(self.status_label.setText, f"{s}"))

        def done(saved, err):
            if err is None:
                from toolbox.tcdoc import operation_log_service
                try:
                    operation_log_service.check_result(saved)
                except Exception as exc:
                    err = exc
            self._set_busy(False)
            if err:
                QMessageBox.warning(self, "操作记录抓取失败", str(err))
                self.app.toast(f"抓取失败：{err}"[:120], "error")
                return
            self._refresh_operation_logs()
            count = saved.get("record_count", 0)
            if not count:
                message = "该文档没有返回操作记录"
                self.status_label.setText(message)
                self.app.toast(message, "info")
                return
            message = (f"操作记录：共 {count} 条（{saved.get('time_min') or '-'} ~ "
                       f"{saved.get('time_max') or '-'}）")
            complete = bool(saved.get("complete", True))
            if not complete:
                message += "；已达单次读取上限，只保留最新部分"
            self.status_label.setText(message + "　（操作记录/）")
            self.app.toast(message, "warning" if not complete else "success")

        run_bg(work, done)

    def _open_dir(self, path):
        path = Path(path)
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.app.toast(f"打开失败：{path}", "warning")

    def _cancel_current(self):
        """请求取消当前采集/拉取：已完成的部分保留，不做回滚。"""
        event = self._cancel_event
        if event is None or event.is_set():
            return
        event.set()
        for btn in (self.collect_btn, self.sync_btn):
            btn.setEnabled(False)
        self.status_label.setText("正在取消……（已完成的部分会保留）")

    def _set_busy(self, busy: bool, text: str = "", refresh: bool = True):
        self._busy = busy
        for name in ("collect_btn",
                     "add_btn", "edit_btn", "del_btn", "probe_btn",
                     "rebuild_btn", "sync_btn", "images_btn",
                     "rev_fetch_btn", "rev_more_btn", "rev_all_btn", "mem_fetch_btn",
                     "oplog_fetch_btn"):
            btn = getattr(self, name, None)
            if btn is not None:
                btn.setEnabled(not busy)
        if self.content_tab_index in self._panels:
            self.preview_panel.set_enabled(not busy)
            self._update_sheet_paging()
            if (not busy and refresh and self.tabs.currentIndex() == self.content_tab_index
                    and self.table_data.isVisible()):
                self._load_sheet_page()
        if refresh and not busy and self._page_visible:
            self._refresh_active_tab()
        self.status_label.setText(text)
        if not busy:
            self.collect_btn.setText("采集指标")
            self.sync_btn.setText("更新本地表格快照")

    # ==================== 采集 ====================

    def _collect(self):
        if self._busy:
            # 运行中再点同一个按钮 = 取消（已完成的部分保留）。
            self._cancel_current()
            return
        if not self.docs:
            self.app.toast("请先添加至少一个腾讯文档", "warning")
            return
        cancel = threading.Event()
        self._cancel_event = cancel
        self._set_busy(True, "正在采集历史记录……")
        self.collect_btn.setText("取消")
        self.collect_btn.setEnabled(True)
        docs = [dict(doc) for doc in self.docs]
        request = self._metric_task_request = object()

        def status(text):
            def apply():
                if not self._closed and self._metric_task_request is request:
                    self.status_label.setText(text)
            post_to_main(apply)

        def work():
            return metrics_reader.capture_all(docs=docs, on_status=status,
                                             cancel=cancel.is_set)

        def done(receipt, err):
            if self._closed or self._metric_task_request is not request:
                return
            results = []
            if not err:
                try:
                    results = metrics_reader.snapshot(receipt)["results"]
                    metrics_reader.check_result(receipt)
                except Exception as exc:
                    err = exc
            self._metric_task_request = None
            self._cancel_event = None
            self._set_busy(False, refresh=False)
            if err:
                if cancel.is_set():
                    self.status_label.setText("已取消采集（已完成的文档保留）")
                    self.app.toast("已取消采集", "info")
                    return
                self.app.toast(f"采集未确认完成：{err}；已发布的本地结果保留，请先检查"[:200], "error")
                return
            ok = [r for r in results if r.get("ok")]
            failed = [r for r in results if not r.get("ok")]
            self.reload()
            browse_total = sum((r.get("browse") or {}).get("total") or 0 for r in ok)
            browse_added = sum((r.get("browse") or {}).get("added") or 0 for r in ok)
            browse_note = (f"，浏览人 {browse_total}（新增 {browse_added}）"
                           if browse_total else "")
            self.status_label.setText(
                f"历史采集已完成：成功 {len(ok)}/{len(results)}"
                f"，历史记录与报表已完整保存{browse_note}")
            if failed:
                detail = "\n".join(f"· {r['name']}：{r.get('error') or '采集未返回可用指标'}" for r in failed)
                QMessageBox.warning(self, "部分文档采集失败",
                                    f"成功 {len(ok)}/{len(results)}。\n\n{detail}")
                self.app.toast(f"{len(failed)} 个文档采集失败", "warning")
            else:
                self.app.toast(f"历史采集完成 {len(ok)}/{len(results)}", "success")

        run_bg(work, done, owner=self)

    # ==================== 报表 / 目录 ====================

    def _rebuild_reports(self):
        if self._busy:
            return
        docs = [dict(doc) for doc in self.docs]
        if not docs:
            self.app.toast("请先添加至少一个腾讯文档", "warning")
            return
        self._set_busy(True, "正在重建全部报表……")
        request = self._metric_task_request = object()

        def done(receipt, err):
            if self._closed or self._metric_task_request is not request:
                return
            result = None
            if not err:
                try:
                    result = metrics_reader.snapshot(receipt)
                    metrics_reader.check_result(receipt)
                except Exception as exc:
                    err = exc
            self._metric_task_request = None
            self._set_busy(False, refresh=False)
            if err:
                self.app.toast(f"重建未确认完成：{err}；已发布的本地结果保留，请先检查"[:200], "error")
                return
            self.reload()
            count, failed = result["succeeded"], result["failed"]
            self.app.toast(
                f"报表重建已完成：成功 {count}/{result['requested']}，失败 {failed}",
                "warning" if failed else "success")

        run_bg(lambda: metrics_reader.rebuild_reports(docs), done, owner=self)

    def _open_data_dir(self):
        path = tc_cfg.data_dir()
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.app.toast(f"打开失败：{path}", "warning")

    def _open_doc_url(self):
        doc = self.current_doc() or {}
        url = str(doc.get("url") or "")
        if url and not QDesktopServices.openUrl(QUrl(url)):
            self.app.toast(f"打开失败：{url}", "warning")

    # ==================== 文档维护 ====================

    def _selected_doc(self) -> dict | None:
        """文档列表页签已并入顶部文档维护，编辑 / 删除直接作用于当前下拉文档。"""
        return self.current_doc()

    def _add_doc(self):
        dialog = _DocDialog(self, None, [(d["key"], d["url"]) for d in self.docs])
        if dialog.exec() != QDialog.Accepted or not dialog.result_doc:
            return
        doc = dialog.result_doc
        docs = self.docs + [doc]
        tc_cfg.save_docs(docs)
        self.reload(prefer_doc_key=doc["key"])
        self.app.toast(f"已添加文档「{doc['name']}」，可直接采集", "success")

    def _edit_doc(self):
        doc = self._selected_doc() or self.current_doc()
        if not doc:
            self.app.toast("请先选择要编辑的文档", "warning")
            return
        dialog = _DocDialog(self, doc, [(d["key"], d["url"]) for d in self.docs])
        if dialog.exec() != QDialog.Accepted or not dialog.result_doc:
            return
        new = dialog.result_doc
        docs = []
        for item in self.docs:
            if item["key"] == doc["key"]:
                docs.append(new)
            else:
                docs.append(item)
        tc_cfg.save_docs(docs)
        self.reload(prefer_doc_key=new["key"])
        self.app.toast(f"已保存「{new['name']}」", "success")

    def _delete_doc(self):
        doc = self._selected_doc() or self.current_doc()
        if not doc:
            self.app.toast("请先选择要删除的文档", "warning")
            return
        count = None
        cached = self._metric_doc_snapshot
        if cached is not None:
            receipt, rows = cached
            try:
                metrics_reader.check_result(receipt)
                if doc["key"] in rows:
                    count = rows[doc["key"]]["records"]
            except Exception:
                pass
        box = QMessageBox(self)
        box.setWindowTitle("删除文档")
        box.setIcon(QMessageBox.Question)
        box.setText(f"确定从清单中删除「{doc['name']}」？")
        note = f"最近读取到 {count} 条指标历史；" if count is not None else "当前历史数量未确认；"
        box.setInformativeText(note + "本操作只删除清单项，全部本地历史保留。"
                               "重新添加同一文档后，可在当前账户下读取已有记录。")
        del_data = QCheckBox("同时删除该文档的历史记录与采集明细")
        box.setCheckBox(del_data)
        yes = box.addButton("删除", QMessageBox.YesRole)
        cancel = box.addButton("取消", QMessageBox.NoRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        if box.clickedButton() is not yes:
            return
        if del_data.isChecked():
            self.app.toast("历史删除不可用，清单尚未修改；如只删除清单项，请取消勾选后重试", "warning")
            return
        tc_cfg.save_docs([d for d in self.docs if d["key"] != doc["key"]])
        self.app.toast(f"已从清单删除文档「{doc['name']}」，本地历史保留", "success")
        self.reload()

    def _probe(self):
        doc = self._selected_doc() or self.current_doc()
        if not doc or self._busy:
            self.app.toast("请先选择要诊断的文档", "warning")
            return
        self._set_busy(True, "正在生成诊断包（会打开浏览器窗口）……")

        def work():
            return tc_engine.collector.probe(
                doc, on_status=lambda s: post_to_main(self.status_label.setText, f"{s}"))

        def done(result, err):
            if err is None:
                try:
                    path = tc_engine.collector.probe_path(result)
                except Exception as exc:
                    err = exc
            self._set_busy(False, refresh=False)
            if err:
                self.app.toast(f"诊断失败：{err}"[:120], "error")
                return
            self.status_label.setText(f"诊断包已生成：{path}")
            self.app.toast(f"诊断包已保存到 调试/{path.name}", "success")

        run_bg(work, done)
