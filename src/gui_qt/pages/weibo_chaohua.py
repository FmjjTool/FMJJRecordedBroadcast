"""微博超话页：解析超话 → 采集运营数据 → 运营历史；帖子采集放在二级页面。

- 输入：超话链接（https://weibo.com/p/100808...）或 100808 开头的超话 ID
- 运营数据：分类排名、今日签到、帖子数、粉丝数、简介，按快照保存并可查询历史趋势
- 帖子：可选「帖子采集（二级）」窗口，按频道游标翻页、按帖子 ID 去重
- 入库：每次采集自动写入 config/weibo_chaohua.db（运营快照 + 可选帖子快照）
- 导出：运营数据 CSV/Excel；帖子 Excel 在二级窗口导出
- 边界：阅读量 / 影响力 / 榜单分数网页端不存在；总数只有「4.8万」这类缩略文案
"""

import os
import threading
import time
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFrame, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QPlainTextEdit, QProgressBar, QPushButton, QSpinBox,
    QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from gui_qt import table_sort, theme
from gui_qt.common import post_to_main, run_bg
from gui_qt.pages.base import BasePage
from platforms import weibo_chaohua as wch
from platforms import weibo_chaohua_store as chs


class WeiboChaohuaPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self._topic_id = ""
        self._info = None
        self._data = {}
        self._busy = False
        self._overview_saved = False
        self._stop_event = threading.Event()
        self._posts_busy = False
        self._posts_stop_event = threading.Event()
        self._channel_rows = []
        self._history_seq = 0
        self._restored_from_db = False
        self._restoring_last = False
        self._last_restore_at = 0.0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        # ---- 输入卡片 ----
        top = QFrame()
        top.setProperty("variant", "card")
        tv = QVBoxLayout(top)
        tv.setContentsMargins(12, 10, 12, 10)
        tv.setSpacing(6)
        row = QHBoxLayout()
        row.addWidget(QLabel("超话链接 / ID"))
        self.input_edit = QLineEdit()
        self.input_edit.setText("https://weibo.com/p/10080857b3593b49a1cef3b2585f65295e0419")
        self.input_edit.setPlaceholderText("也可粘贴其他超话链接或 100808... 开头的超话 ID")
        self.input_edit.returnPressed.connect(self._do_collect_overview)
        row.addWidget(self.input_edit, 1)
        self.parse_btn = QPushButton("采集运营数据")
        self.parse_btn.clicked.connect(self._do_collect_overview)
        row.addWidget(self.parse_btn)
        tv.addLayout(row)

        self.overview_label = QLabel("输入超话链接或 ID 后点「采集运营数据」，"
                                     "一次完成解析、运营指标保存和历史刷新。")
        self.overview_label.setProperty("role", "muted")
        self.overview_label.setWordWrap(True)
        tv.addWidget(self.overview_label)
        layout.addWidget(top)

        # ---- 运营操作 ----
        act_card = QFrame()
        act_card.setProperty("variant", "card")
        av = QVBoxLayout(act_card)
        av.setContentsMargins(12, 10, 12, 10)
        av.setSpacing(6)
        ops = QHBoxLayout()

        self.crawl_btn = QPushButton("帖子采集（二级）")
        self.crawl_btn.setEnabled(False)
        self.crawl_btn.clicked.connect(self._show_posts_dialog)
        ops.addWidget(self.crawl_btn)
        ops.addStretch(1)
        self.export_btn = QPushButton("导出运营数据")
        self.export_btn.setEnabled(False)
        self.export_btn.setStyleSheet(
            "background: #1565c0; color: white; padding: 5px 14px; border-radius: 4px;")
        self.export_btn.clicked.connect(self._do_export)
        ops.addWidget(self.export_btn)
        self.open_dir_btn = QPushButton("打开导出目录")
        self.open_dir_btn.clicked.connect(self._open_export_dir)
        ops.addWidget(self.open_dir_btn)
        av.addLayout(ops)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(8)
        av.addWidget(self.progress)
        self.status_label = QLabel("等待解析超话")
        self.status_label.setProperty("role", "muted")
        self.status_label.setWordWrap(True)
        av.addWidget(self.status_label)
        layout.addWidget(act_card)

        # ---- 运营历史（主视图，占满剩余空间） ----
        layout.addWidget(self._build_history_tab(), 1)

        # ---- 帖子采集（二级页面，不占主界面） ----
        self.posts_dialog = self._build_posts_dialog()

    # ==================== UI 构建 ====================
    def _build_posts_dialog(self):
        """帖子采集与帖子明细放在独立二级页面，不占主界面。"""
        dialog = QDialog(self)
        dialog.setWindowTitle("帖子采集（二级）")
        dialog.resize(1080, 760)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        head = QHBoxLayout()
        title = QLabel("帖子采集（可选，独立于运营数据）")
        title.setProperty("role", "sectionTitle")
        head.addWidget(title)
        head.addStretch(1)
        self.select_all_btn = QPushButton("全选")
        self.select_all_btn.clicked.connect(lambda: self._set_all_checked(True))
        head.addWidget(self.select_all_btn)
        self.select_none_btn = QPushButton("全不选")
        self.select_none_btn.clicked.connect(lambda: self._set_all_checked(False))
        head.addWidget(self.select_none_btn)
        layout.addLayout(head)

        self.ch_table = QTableWidget(0, 5)
        self.ch_table.setHorizontalHeaderLabels(["采集", "频道", "flowId", "最大页数", "本次采集"])
        self.ch_table.verticalHeader().setVisible(False)
        self.ch_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.ch_table.setSelectionMode(QTableWidget.NoSelection)
        self.ch_table.setAlternatingRowColors(True)
        self.ch_table.setMinimumHeight(180)
        header = self.ch_table.horizontalHeader()
        header.resizeSection(0, 56)
        header.resizeSection(1, 110)
        header.resizeSection(3, 90)
        header.resizeSection(4, 210)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        self._ch_sorter = table_sort.install(self.ch_table, skip_columns=(0, 3, 4))
        layout.addWidget(self.ch_table)

        ops = QHBoxLayout()
        self.posts_start_btn = QPushButton("采集帖子")
        self.posts_start_btn.setStyleSheet(
            "background: #2e7d32; color: white; padding: 6px 16px; border-radius: 4px;")
        self.posts_start_btn.clicked.connect(self._do_crawl_posts)
        ops.addWidget(self.posts_start_btn)
        self.posts_stop_btn = QPushButton("停止")
        self.posts_stop_btn.setEnabled(False)
        self.posts_stop_btn.clicked.connect(self._do_stop_posts)
        ops.addWidget(self.posts_stop_btn)
        ops.addStretch(1)
        self.posts_export_btn = QPushButton("导出帖子 Excel")
        self.posts_export_btn.setEnabled(False)
        self.posts_export_btn.setStyleSheet(
            "background: #1565c0; color: white; padding: 5px 14px; border-radius: 4px;")
        self.posts_export_btn.clicked.connect(self._do_export_posts)
        ops.addWidget(self.posts_export_btn)
        layout.addLayout(ops)

        self.posts_progress = QProgressBar()
        self.posts_progress.setRange(0, 100)
        self.posts_progress.setValue(0)
        self.posts_progress.setTextVisible(False)
        self.posts_progress.setFixedHeight(8)
        layout.addWidget(self.posts_progress)
        self.posts_status = QLabel("选择频道后点「采集帖子」")
        self.posts_status.setProperty("role", "muted")
        self.posts_status.setWordWrap(True)
        layout.addWidget(self.posts_status)

        self.posts_tabs = QTabWidget()
        self.posts_tabs.addTab(self._build_posts_tab(), "帖子明细")
        self.posts_tabs.addTab(self._build_stats_tab(), "统计概览")
        layout.addWidget(self.posts_tabs, 1)
        return dialog

    def _show_posts_dialog(self):
        if not self._info:
            self.status_label.setText("请先解析超话")
            return
        if not self._channel_rows:
            self.status_label.setText("请先点「采集运营数据」解析频道后再采集帖子")
            return
        self.posts_dialog.show()
        self.posts_dialog.raise_()
        self.posts_dialog.activateWindow()

    def _build_posts_tab(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(4, 6, 4, 4)
        v.setSpacing(4)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("频道"))
        self.channel_filter = QComboBox()
        self.channel_filter.addItem("全部频道", "")
        self.channel_filter.currentIndexChanged.connect(self._refresh_results)
        bar.addWidget(self.channel_filter)
        self.kw_edit = QLineEdit()
        self.kw_edit.setPlaceholderText("搜索作者 / 正文")
        self.kw_edit.textChanged.connect(self._refresh_results)
        bar.addWidget(self.kw_edit, 1)
        self.count_label = QLabel("0 条")
        self.count_label.setProperty("role", "muted")
        bar.addWidget(self.count_label)
        v.addLayout(bar)

        self.posts_table = QTableWidget(0, 10)
        self.posts_table.setHorizontalHeaderLabels(
            ["时间", "频道", "作者", "赞", "评论", "转发", "图片", "地区", "设备", "正文"])
        self.posts_table.verticalHeader().setVisible(False)
        self.posts_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.posts_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.posts_table.setAlternatingRowColors(True)
        head = self.posts_table.horizontalHeader()
        for column, width in enumerate([142, 86, 150, 58, 58, 58, 58, 100, 130]):
            head.resizeSection(column, width)
        head.setSectionResizeMode(9, QHeaderView.Stretch)
        # 表头点击排序（数据只存在单元格里，不需要同步记录列表）
        self._posts_sorter = table_sort.install(self.posts_table, skip_columns=())
        v.addWidget(self.posts_table, 1)
        return page

    def _build_stats_tab(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(4, 6, 4, 4)
        self.stats_view = QPlainTextEdit()
        self.stats_view.setReadOnly(True)
        self.stats_view.setPlaceholderText("完成一次采集后显示统计概览")
        v.addWidget(self.stats_view)
        return page

    def _build_history_tab(self):
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(4, 6, 4, 4)
        v.setSpacing(4)

        bar = QHBoxLayout()
        hint = QLabel("运营历史来自 config/weibo_chaohua.db（数据库查询）")
        hint.setProperty("role", "muted")
        bar.addWidget(hint)
        bar.addStretch(1)
        bar.addWidget(QLabel("范围"))
        self.history_range = QComboBox()
        for label, days in (("全部", None), ("最近 7 天", 7), ("最近 30 天", 30),
                            ("最近 90 天", 90), ("最近 365 天", 365)):
            self.history_range.addItem(label, days)
        self.history_range.currentIndexChanged.connect(self._refresh_history)
        bar.addWidget(self.history_range)
        self.history_keyword = QLineEdit()
        self.history_keyword.setPlaceholderText("搜索日期 / 排名 / 签到 / 帖子 / 粉丝")
        self.history_keyword.textChanged.connect(self._refresh_history)
        bar.addWidget(self.history_keyword, 1)
        refresh_btn = QPushButton("刷新历史")
        refresh_btn.clicked.connect(self._refresh_history)
        bar.addWidget(refresh_btn)
        open_db_btn = QPushButton("打开数据库目录")
        open_db_btn.clicked.connect(self._open_db_dir)
        bar.addWidget(open_db_btn)
        v.addLayout(bar)

        self.history_table = QTableWidget(0, 9)
        self.history_table.setHorizontalHeaderLabels([
            "采集时间", "分类排名", "排名变化", "今日签到", "签到变化",
            "帖子数", "帖子变化", "粉丝数", "粉丝变化"])
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.history_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.history_table.setAlternatingRowColors(True)
        head = self.history_table.horizontalHeader()
        for column, width in enumerate([150, 130, 80, 100, 80, 90, 80, 120, 80]):
            head.resizeSection(column, width)
        head.setSectionResizeMode(8, QHeaderView.Stretch)
        v.addWidget(self.history_table, 1)
        self.history_hint = QLabel("变化列与上一条快照对比：绿色表示增加，红色表示减少；排名变化绿色表示名次上升。")
        self.history_hint.setProperty("role", "caption")
        v.addWidget(self.history_hint)
        return page

    # ==================== 运营采集 ====================
    def _render_overview(self, info):
        labels = " / ".join(info.get("labels") or [])
        fans = f'{info.get("fans_label") or "粉丝"} {info.get("fans_str") or "-"}'
        lines = [
            f'{info.get("nick") or "（未命名超话）"}'
            + (f"｜ {labels}" if labels else ""),
            f'超话 ID：{info.get("topic_id") or self._topic_id}',
            f'帖子 {info.get("post_count_str") or "-"} ｜ {fans}',
        ]
        if info.get("desc"):
            lines.append(f'简介：{info["desc"]}')
        self.overview_label.setText("\n".join(lines))

    # ==================== 频道表 ====================
    def _populate_channels(self, channels):
        self._channel_rows = []
        self.ch_table.setRowCount(len(channels))
        for row, channel in enumerate(channels):
            check = QCheckBox()
            check.setChecked(True)
            holder = QWidget()
            h = QHBoxLayout(holder)
            h.setContentsMargins(0, 0, 0, 0)
            h.setAlignment(Qt.AlignCenter)
            h.addWidget(check)
            self.ch_table.setCellWidget(row, 0, holder)

            self.ch_table.setItem(row, 1, QTableWidgetItem(channel.get("name") or "频道"))
            flow_item = QTableWidgetItem(channel.get("flow_id") or "")
            flow_item.setToolTip(channel.get("flow_id") or "")
            self.ch_table.setItem(row, 2, flow_item)

            spin = QSpinBox()
            spin.setRange(1, 500)
            spin.setValue(int(channel.get("max_pages") or 10))
            spin.setToolTip("该频道最大翻页数（每页约 15 条；1 秒/页，过大耗时较长）")
            self.ch_table.setCellWidget(row, 3, spin)

            status = QLabel("待采集")
            status.setProperty("role", "muted")
            self.ch_table.setCellWidget(row, 4, status)
            self._channel_rows.append({
                "name": channel.get("name") or "频道",
                "flow_id": channel.get("flow_id") or "",
                "check": check,
                "spin": spin,
                "status": status,
            })
        # 行号与 self._channel_rows 下标一致，排序时同步重排记录列表
        self._ch_sorter.attach(self._channel_rows).apply()

    def _set_all_checked(self, checked):
        for row in self._channel_rows:
            row["check"].setChecked(bool(checked))

    # ==================== 采集 ====================
    def _do_collect_overview(self):
        if self._busy:
            return
        raw = self.input_edit.text().strip()
        if not raw:
            self.status_label.setText("请先输入超话链接或 ID")
            return
        try:
            topic_id = wch.extract_topic_id(raw)
        except ValueError as exc:
            self.status_label.setText(f"{exc}")
            return
        self._stop_event.clear()
        self._set_busy(True, f"正在采集运营数据 {topic_id} ...")

        def work():
            info = wch.fetch_overview(topic_id)
            info.setdefault("topic_id", topic_id)
            saved = chs.save_overview(info)
            return {"info": info, "db": saved}

        def done(payload, err):
            if err:
                self._set_busy(False)
                self.status_label.setText(f"运营数据采集失败：{err}")
                self.app.toast(f"超话运营数据采集失败：{err}", "warning")
                return
            payload = payload or {}
            info = payload.get("info") or {}
            db = payload.get("db") or {}
            new_topic = info.get("topic_id") or topic_id
            changed = new_topic != self._topic_id
            self._topic_id = new_topic
            self._info = info
            self._overview_saved = True
            self._restored_from_db = True
            self._render_overview(info)
            self._populate_channels(info.get("channels") or [])
            if changed:
                self._data = {}
                self._reset_results()
            self._refresh_history()
            self._set_busy(False)
            labels = info.get("labels") or []
            checkin = next((item for item in labels if "签到" in item), "")
            category = next((item for item in labels if "签到" not in item), "")
            summary = " ｜ ".join(item for item in (category, checkin) if item)
            db_note = f'；数据库累计 {db.get("snapshot_count", 0)} 次' if db else ""
            self.status_label.setText(
                f'运营数据已保存：{summary or "-"} ｜ 帖子 {info.get("post_count_str") or "-"}'
                f' ｜ {info.get("fans_label") or "粉丝"} {info.get("fans_str") or "-"}{db_note}')
            self.app.toast("超话运营数据已保存", "success")

        run_bg(work, done)

    def _do_crawl_posts(self):
        if self._posts_busy:
            return
        if not self._info or not self._channel_rows:
            self.posts_status.setText("请先解析超话")
            return
        selected = []
        for row in self._channel_rows:
            if not row["check"].isChecked():
                row["status"].setText("未选择")
                continue
            row["status"].setText("等待中")
            selected.append({
                "name": row["name"],
                "flow_id": row["flow_id"],
                "max_pages": row["spin"].value(),
            })
        if not selected:
            self.posts_status.setText("请至少勾选一个频道")
            return

        topic_id = self._topic_id
        info = self._info
        started_at = time.time()
        self._posts_stop_event.clear()
        self._set_posts_busy(True, "正在换取访客身份 ...", stoppable=True)

        def work():
            client = wch.ChaohuaClient(
                topic_id,
                progress=lambda message: post_to_main(self._on_progress, message),
                stop_event=self._posts_stop_event,
            )
            data = client.crawl(selected)
            try:
                db_result = chs.save_crawl(
                    info, data, started_at, time.time(),
                    status="stopped" if self._posts_stop_event.is_set() else "done")
            except Exception as exc:  # 数据库失败不影响本次结果展示
                db_result = {"error": str(exc)}
            return {"data": data, "db": db_result}

        def done(payload, err):
            if err:
                self._set_posts_busy(False)
                self.posts_status.setText(f"采集失败：{err}")
                self.app.toast(f"超话帖子采集失败：{err}", "warning")
                return
            payload = payload or {}
            self._data = payload.get("data") or {}
            self._overview_saved = True
            db = payload.get("db") or {}
            self._set_posts_busy(False)
            for row in self._channel_rows:
                posts = self._data.get(row["name"])
                if posts is not None:
                    row["status"].setText(f"{len(posts)} 条")
                elif row["check"].isChecked():
                    row["status"].setText("未采集")
                else:
                    row["status"].setText("未选择")
            self._refresh_channel_filter()
            self._refresh_results()
            self._refresh_stats()
            self._refresh_history()
            unique = len(wch.merge_posts(self._data))
            raw_total = sum(len(posts) for posts in self._data.values())
            stopped = self._posts_stop_event.is_set()
            prefix = " 已停止" if stopped else " 采集完成"
            if db.get("error"):
                db_note = f"； 数据库保存失败：{db['error']}"
                self.app.toast(f"数据库保存失败：{db['error']}", "warning")
            elif db:
                db_note = (f'；数据库累计 {db.get("total_posts", 0)} 条'
                           f'（本次新增 {db.get("new_posts", 0)}）')
            else:
                db_note = ""
            self.posts_status.setText(
                f"{prefix}：{raw_total} 条（跨频道去重后 {unique} 条），可导出帖子 Excel{db_note}")
            self.app.toast(
                f"超话帖子采集{'已停止' if stopped else '完成'}：去重后 {unique} 条", "success")

        run_bg(work, done)

    def _on_progress(self, message):
        self.posts_status.setText(f"{message}")

    def _do_stop_posts(self):
        if not self._posts_busy:
            return
        self._posts_stop_event.set()
        self.posts_stop_btn.setEnabled(False)
        self.posts_status.setText("正在停止（等待当前页结束）...")

    # ==================== 结果展示 ====================
    def _reset_results(self):
        self.channel_filter.blockSignals(True)
        self.channel_filter.clear()
        self.channel_filter.addItem("全部频道", "")
        self.channel_filter.blockSignals(False)
        self.posts_table.setRowCount(0)
        self.count_label.setText("0 条")
        self.stats_view.setPlainText("")
        self.posts_export_btn.setEnabled(False)
        self.posts_progress.setRange(0, 100)
        self.posts_progress.setValue(0)

    def _refresh_channel_filter(self):
        current = self.channel_filter.currentData()
        self.channel_filter.blockSignals(True)
        self.channel_filter.clear()
        self.channel_filter.addItem("全部频道", "")
        for name in self._data:
            self.channel_filter.addItem(name, name)
        index = self.channel_filter.findData(current) if current else 0
        self.channel_filter.setCurrentIndex(max(0, index))
        self.channel_filter.blockSignals(False)

    def _refresh_results(self):
        channel = self.channel_filter.currentData() or ""
        keyword = self.kw_edit.text().strip().casefold()
        rows = []
        for name, posts in self._data.items():
            if channel and name != channel:
                continue
            for post in posts:
                if keyword:
                    haystack = f'{post.get("author", "")} {post.get("text", "")}'.casefold()
                    if keyword not in haystack:
                        continue
                rows.append((name, post))
        rows.sort(key=lambda item: item[1].get("dt") or datetime.min, reverse=True)

        table = self.posts_table
        table.setUpdatesEnabled(False)
        table.setRowCount(len(rows))
        for index, (name, post) in enumerate(rows):
            values = [
                post.get("dt_str", ""), name, post.get("author", ""),
                post.get("likes", 0), post.get("comments", 0), post.get("reposts", 0),
                post.get("pics", 0), post.get("region", ""), post.get("source", ""),
                post.get("text", ""),
            ]
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if column in (3, 4, 5, 6):
                    item.setTextAlignment(Qt.AlignCenter)
                if column == 9:
                    item.setToolTip(str(value))
                table.setItem(index, column, item)
        table.setUpdatesEnabled(True)
        self._posts_sorter.apply()
        self.count_label.setText(f"{len(rows)} 条")

    def _refresh_stats(self):
        if not self._data:
            self.stats_view.setPlainText("")
            return
        info = self._info or {}
        summary = wch.build_summary(self._data)
        lines = [
            f'超话：{info.get("nick") or "-"}（{info.get("topic_id") or "-"}）',
            f'状态：{" / ".join(info.get("labels") or []) or "-"}',
            f'页面文案：帖子 {info.get("post_count_str") or "-"}'
            f'｜{info.get("fans_label") or "粉丝"} {info.get("fans_str") or "-"}',
            f'本次唯一帖子：{summary["unique"]} 条（含频道重复 {summary["raw_total"]} 条）',
            "",
            "【频道统计】",
        ]
        for channel in summary["channels"]:
            lines.append(
                f'{channel["name"]:<8} {channel["count"]:>5} 条  '
                f'均赞 {channel["avg_likes"]:>6.1f}  中位 {channel["median_likes"]:>5.0f}  '
                f'最高 {channel["max_likes"]:>5}  带图 {channel["pic_rate"]:>3.0f}%  '
                f'作者 {channel["authors"]:>4}  {channel["start"]} ~ {channel["end"]}'
            )

        daily = summary.get("daily") or []
        if daily:
            lines.extend(["", "【每日互动（最近 30 天）】"])
            for day, item in daily[-30:]:
                lines.append(f"{day}  {item['count']:>4} 帖  "
                             f"赞 {item['likes']:>6}  评 {item['comments']:>5}  转 {item['reposts']:>5}")

        lines.extend(["", "【发帖 TOP10】"])
        for rank, (author, count) in enumerate(summary["authors_top"], 1):
            lines.append(f"{rank:>2}. {author}  {count} 帖")

        lines.extend(["", "【获赞 TOP10】"])
        for rank, (author, likes, max_likes) in enumerate(summary["likes_top"], 1):
            lines.append(f"{rank:>2}. {author}  {likes} 赞（最高单帖 {max_likes}）")

        lines.extend(["", "【月度分布（最近 12 个月）】"])
        for month, item in summary["months"][-12:]:
            lines.append(f"{month}  {item['count']:>4} 帖  "
                         f"均赞 {item['likes'] / item['count']:.1f}  最高 {item['max']}")

        lines.extend(["", "【设备 TOP10】"])
        for name, count in summary["sources_top"]:
            lines.append(f"{name}  {count}")

        lines.extend(["", "【地区 TOP10】"])
        for name, count in summary["regions_top"]:
            lines.append(f"{name}  {count}")

        lines.extend(["", "【发帖时段（0-23 点）】"])
        lines.append("".join(f"{hour:02d}:{count}" for hour, count in enumerate(summary["hours"])))

        lines.extend(["", "【星期分布】"])
        lines.append("".join(f"{wch.WEEKDAY_NAMES[index]}:{count}"
                               for index, count in enumerate(summary["weekdays"])))

        lines.extend([
            "",
            "提示：阅读量 / 影响力 / 榜单分数网页端不存在；"
            "「最新」频道深翻会混入零星老帖，时间趋势建议只取近期连续区间。",
        ])
        self.stats_view.setPlainText("\n".join(lines))

    # ==================== 历史分析 ====================
    def _refresh_history(self):
        if not self._topic_id:
            self.history_table.setRowCount(0)
            self.history_hint.setText("解析超话后显示运营历史")
            return
        topic_id = self._topic_id
        days = self.history_range.currentData()
        keyword = self.history_keyword.text().strip()
        self._history_seq += 1
        seq = self._history_seq
        self.history_table.setRowCount(0)
        self.history_hint.setText("正在读取运营历史...")

        def work():
            return chs.load_overview_history(topic_id, days=days, keyword=keyword)

        def done(rows, err):
            if seq != self._history_seq or topic_id != self._topic_id:
                return
            if err:
                self.history_table.setRowCount(0)
                self.history_hint.setText(f"读取运营历史失败：{err}")
                return
            self._render_history(rows or [])

        run_bg(work, done)

    @staticmethod
    def _delta_text(delta):
        if delta is None:
            return "-"
        if delta == 0:
            return "0"
        return f"{'↑' if delta > 0 else '↓'}{abs(delta)}"

    def _render_history(self, rows):
        table = self.history_table
        table.setUpdatesEnabled(False)
        table.setRowCount(len(rows))
        for index, row in enumerate(reversed(rows)):
            values = [
                datetime.fromtimestamp(row["captured_at"]).strftime("%Y-%m-%d %H:%M:%S"),
                row.get("category_text") or "-",
                self._delta_text(row.get("rank_delta")),
                row.get("checkin_text") or "-",
                self._delta_text(row.get("checkin_delta")),
                row.get("post_count_str") or "-",
                self._delta_text(row.get("post_delta")),
                f'{row.get("fans_label") or "粉丝"} {row.get("fans_str") or "-"}',
                self._delta_text(row.get("fans_delta")),
            ]
            deltas = [row.get("rank_delta"), row.get("checkin_delta"),
                      row.get("post_delta"), row.get("fans_delta")]
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                if column in (2, 4, 6, 8):
                    item.setTextAlignment(Qt.AlignCenter)
                    delta = deltas[(column - 2) // 2]
                    if delta is not None and delta != 0:
                        item.setForeground(QColor(theme.color(
                            "success" if delta > 0 else "danger")))
                elif column in (0, 1, 3, 5, 7):
                    item.setTextAlignment(Qt.AlignCenter if column != 7 else Qt.AlignLeft)
                table.setItem(index, column, item)
        table.setUpdatesEnabled(True)
        self.history_hint.setText(f"共 {len(rows)} 次运营快照；变化列与上一条快照对比。")

    def _open_db_dir(self):
        try:
            path = chs.db_path().parent
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(str(path))
        except Exception as exc:
            self.app.toast(f"打开数据库目录失败：{exc}", "warning")

    # ==================== 导出 ====================
    def _do_export(self):
        if self._busy:
            return
        if not self._info:
            self.status_label.setText("请先解析超话")
            return
        info, topic_id = self._info, self._topic_id
        self._set_busy(True, "正在生成运营数据 Excel ...")

        def work():
            snapshots = chs.load_overview_history(topic_id) if topic_id else []
            return wch.export_xlsx(info, {}, snapshots=snapshots)

        def done(path, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"导出失败：{err}")
                self.app.toast(f"Excel 导出失败：{err}", "warning")
                return
            self.status_label.setText(f"运营数据已导出：{path}")
            self.status_label.setToolTip(str(path))
            self.app.toast(f"超话运营数据已导出：{path.name}", "success")

        run_bg(work, done)

    def _do_export_posts(self):
        if self._posts_busy or not self._data:
            self.posts_status.setText("请先采集帖子")
            return
        info, data, topic_id = self._info, self._data, self._topic_id
        self._set_posts_busy(True, "正在生成帖子 Excel ...")
        self.posts_export_btn.setEnabled(False)

        def work():
            snapshots = chs.load_overview_history(topic_id) if topic_id else []
            return wch.export_xlsx(info, data, snapshots=snapshots)

        def done(path, err):
            self._set_posts_busy(False)
            if err:
                self.posts_status.setText(f"导出失败：{err}")
                self.app.toast(f"帖子 Excel 导出失败：{err}", "warning")
                return
            self.posts_status.setText(f"帖子数据已导出：{path}")
            self.app.toast(f"超话帖子数据已导出：{path.name}", "success")

        run_bg(work, done)

    def _open_export_dir(self):
        try:
            from toolbox.config_manager import get_export_subdir
            path = get_export_subdir("weibo_chaohua")
            os.startfile(str(path))
        except Exception as exc:
            self.app.toast(f"打开导出目录失败：{exc}", "warning")

    # ==================== 状态 ====================
    def _set_busy(self, busy, text="", stoppable=False):
        self._busy = busy
        self.input_edit.setEnabled(not busy)
        self.parse_btn.setEnabled(not busy)

        self.crawl_btn.setEnabled(not busy and bool(self._info))
        self.export_btn.setEnabled(not busy and bool(self._info))
        if busy:
            self.progress.setRange(0, 0)
        else:
            self.progress.setRange(0, 100)
            self.progress.setValue(100 if self._overview_saved else 0)
        if text:
            self.status_label.setText(text)

    def _set_posts_busy(self, busy, text="", stoppable=False):
        self._posts_busy = busy
        self.posts_start_btn.setEnabled(not busy)
        self.select_all_btn.setEnabled(not busy)
        self.select_none_btn.setEnabled(not busy)
        self.ch_table.setEnabled(not busy)
        self.posts_stop_btn.setEnabled(busy and stoppable)
        self.posts_export_btn.setEnabled(not busy and bool(self._data))
        if busy:
            self.posts_progress.setRange(0, 0)
        else:
            self.posts_progress.setRange(0, 100)
            self.posts_progress.setValue(100 if self._data else 0)
        if text:
            self.posts_status.setText(text)

    # ==================== 进入页面自动恢复 ====================
    def on_show(self):
        """进入页面时自动加载上次运营数据；切回时按需刷新历史。"""
        if self._busy:
            return
        if not self._restored_from_db:
            self._load_last_topic()
        elif (self._topic_id
              and time.monotonic() - self._last_restore_at > 30):
            self._last_restore_at = time.monotonic()
            self._refresh_history()

    def _load_last_topic(self):
        if self._busy or self._restoring_last:
            return
        self._restoring_last = True
        self._last_restore_at = time.monotonic()

        def work():
            return chs.load_latest_topic()

        def done(topic, err):
            self._restoring_last = False
            if self._busy:
                return
            if err:
                self.status_label.setText(f"读取上次运营数据失败：{err}")
                return
            topic = topic or {}
            topic_id = topic.get("topic_id") or ""
            if not topic_id:
                return
            changed = topic_id != self._topic_id
            self._topic_id = topic_id
            self._info = {
                "topic_id": topic_id,
                "nick": topic.get("nick") or "",
                "labels": topic.get("labels") or [],
                "desc": topic.get("desc") or "",
                "post_count_str": topic.get("post_count_str") or "",
                "fans_label": topic.get("fans_label") or "",
                "fans_str": topic.get("fans_str") or "",
                "url": topic.get("url") or "",
            }
            self._overview_saved = True
            self.input_edit.setText(topic.get("url") or topic_id)
            self._render_overview(self._info)
            if changed:
                self._populate_channels([])
            self._refresh_history()
            self._set_busy(False)
            self._restored_from_db = True
            stamp = ""
            try:
                last_seen = float(topic.get("last_seen") or 0)
                if last_seen:
                    stamp = datetime.fromtimestamp(last_seen).strftime("%Y-%m-%d %H:%M")
            except (TypeError, ValueError, OSError):
                stamp = ""
            suffix = f"（最近采集 {stamp}）" if stamp else ""
            self.status_label.setText(
                f"已加载上次运营数据{suffix}，点「采集运营数据」可更新")

        run_bg(work, done)

    def on_hide(self):
        self._stop_event.set()
        self._posts_stop_event.set()

    def shutdown(self):
        self._stop_event.set()
        self._posts_stop_event.set()
