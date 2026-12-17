"""日历浏览页（PySide6 版）：三级视图 年 → 月 → 日。"""

import os
from calendar import monthrange
from datetime import date

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea,
    QSizePolicy, QVBoxLayout, QWidget,
)

from toolbox.date_folders import scan_date_folders
from toolbox.config_manager import get_rename_config

from gui_qt.common import run_bg
from gui_qt.pages.base import BasePage


class DayCell(QFrame):
    """日期格：内容从顶部开始往下排（日期在上、文件夹信息在下）。"""

    clicked = Signal()

    def __init__(self, day, file_count=None, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor if file_count is not None
                       else Qt.ArrowCursor)
        v = QVBoxLayout(self)
        v.setContentsMargins(6, 4, 6, 4)
        v.setSpacing(2)
        v.setAlignment(Qt.AlignTop)
        num = QLabel(str(day))
        num.setStyleSheet(
            "font-size: 14px; font-weight: bold; background: transparent; border: none;")
        v.addWidget(num)
        if file_count is not None:
            info = QLabel(f"{file_count}")
            info.setStyleSheet("font-size: 11px; background: transparent; border: none;")
            v.addWidget(info)
            v.addStretch(1)
            num.setStyleSheet(
                "font-size: 14px; font-weight: bold; background: transparent; "
                "border: none; color: palette(link-visited);")
            info.setStyleSheet(
                "font-size: 11px; background: transparent; border: none;"
                " color: palette(link-visited);")
            self.setStyleSheet(
                "DayCell { background: palette(midlight); border-radius: 4px;"
                " border: 1px solid transparent; }"
                "DayCell:hover { background: palette(alternate-base);"
                " border-color: palette(link-visited); }")
        else:
            v.addStretch(1)
            self.setStyleSheet(
                "DayCell { background: palette(alternate-base); border-radius: 4px;"
                " border: 1px solid transparent; }")

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.cursor().shape() == Qt.PointingHandCursor:
            self.clicked.emit()
            return
        super().mousePressEvent(event)


class CalendarPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self.date_map = {}
        self.current_level = "year"
        self.current_year = None
        self.current_month = None
        self._scan_serial = 0
        self._scan_running = False
        self._scan_request = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(6)

        top = QHBoxLayout()
        self.back_btn = QPushButton("返回")
        self.back_btn.clicked.connect(self._go_back)
        self.back_btn.setEnabled(False)
        top.addWidget(self.back_btn)
        top.addWidget(QPushButton("刷新", clicked=self._scan))
        self.breadcrumb = QLabel("年视图")
        self.breadcrumb.setStyleSheet("font-weight: bold; font-size: 14px;")
        top.addWidget(self.breadcrumb)
        top.addStretch(1)
        layout.addLayout(top)

        self.grid_area = QScrollArea()
        self.grid_area.setWidgetResizable(True)
        self.grid_widget = QWidget()
        self.grid = QGridLayout(self.grid_widget)
        self.grid_area.setWidget(self.grid_widget)
        layout.addWidget(self.grid_area, 1)

        self._scan()

    def _clear_grid(self):
        while self.grid.count():
            item = self.grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        # 清掉上一视图设置的行列拉伸（否则残留 stretch 影响新视图布局）
        for r in range(32):
            self.grid.setRowStretch(r, 0)
        for c in range(7):
            self.grid.setColumnStretch(c, 0)

    def _stretch_grid(self, rows, cols):
        """格子撑满整个滚动区：行/列均分拉伸（原挤在顶部留大片空白）。"""
        for r in range(rows):
            self.grid.setRowStretch(r, 1)
        for c in range(cols):
            self.grid.setColumnStretch(c, 1)

    def _scan(self):
        """读取日期目录时让界面保持可操作，重复刷新合并为最新目录。"""
        if self._disposed:
            return
        root = self.app.work_dir
        if self._scan_running and self._scan_request[1] == root:
            return
        self._scan_serial += 1
        self._scan_request = (self._scan_serial, root)
        if not self._scan_running:
            self._start_scan()

    def preload_is_pending(self):
        return not self._disposed and self._scan_running

    def _start_scan(self):
        serial, root = self._scan_request
        try:
            skip_subfolders = tuple(get_rename_config().skip_subfolders)
        except Exception:
            skip_subfolders = ()
        self._scan_running = True

        def work():
            exists = os.path.isdir(root)
            return exists, scan_date_folders(root, skip_subfolders=skip_subfolders) if exists else []

        def done(result, err):
            if self._disposed:
                return
            self._scan_running = False
            if serial != self._scan_request[0]:
                self._start_scan()
                return
            if root != self.app.work_dir:
                self._scan()
                return
            self._apply_scan(root, result, err)

        try:
            run_bg(work, done, owner=self)
        except Exception:
            done(None, "无法开始读取日期文件夹")

    def _apply_scan(self, root, result, err):
        self.date_map = {}
        if err:
            self._clear_grid()
            self.grid.addWidget(QLabel("读取日期文件夹失败，请点击「刷新」重试"), 0, 0)
            self.breadcrumb.setText("读取失败")
            return
        exists, folders = result
        if not exists:
            self._clear_grid()
            lbl = QLabel("（工作目录不存在，请先设置）")
            lbl.setStyleSheet("color: theme(warning);")
            self.grid.addWidget(lbl, 0, 0)
            return
        for name, _ in folders:
            try:
                dt = date(int(name[:4]), int(name[4:6]), int(name[6:8]))
                self.date_map[dt] = name
            except Exception:
                continue
        if not self.date_map:
            self._clear_grid()
            lbl = QLabel(f"（未找到日期文件夹）\n当前目录: {root}")
            lbl.setStyleSheet("color: theme(warning);")
            self.grid.addWidget(lbl, 0, 0)
            self.breadcrumb.setText("无数据")
            return
        self.current_level = "year"
        self.current_year = None
        self.current_month = None
        self._show_year_view()

    def _go_back(self):
        if self.current_level == "month":
            self.current_level = "year"
            self._show_year_view()
        elif self.current_level == "day":
            self.current_level = "month"
            self._show_month_view()

    def _show_year_view(self):
        self._clear_grid()
        self.breadcrumb.setText("年视图 — 点击年份进入月份")
        self.back_btn.setEnabled(False)
        data_years = {d.year for d in self.date_map}
        end_year = max([date.today().year, *data_years])
        years = sorted(set(range(2015, end_year + 1)) | data_years, reverse=True)
        if not years:
            lbl = QLabel("（无日期文件夹，请检查工作目录）")
            lbl.setStyleSheet("color: palette(placeholder-text);")
            self.grid.addWidget(lbl, 0, 0)
            return
        for i, y in enumerate(years):
            days = sum(1 for d in self.date_map if d.year == y)
            months = len({d.month for d in self.date_map if d.year == y})
            if days:
                btn = QPushButton(f"{y} 年\n{days} 天 / {months} 个月")
                btn.setStyleSheet(
                    "QPushButton { background: palette(midlight); color: palette(link);"
                    " font-size: 15px; font-weight: bold; }"
                    "QPushButton:hover { background: palette(highlight);"
                    " color: palette(highlighted-text); }")
                btn.clicked.connect(lambda checked, yr=y: self._open_year(yr))
            else:
                btn = QPushButton(f"{y} 年\n无数据")
                btn.setStyleSheet(
                    "QPushButton { background: palette(alternate-base);"
                    " color: palette(placeholder-text); font-size: 15px; }")
                btn.setEnabled(False)
            btn.setMinimumHeight(70)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            # 3 列 n 行排列（用户要求；原 4 列）
            self.grid.addWidget(btn, i // 3, i % 3)
        rows = (len(years) + 2) // 3
        self._stretch_grid(rows, 3)

    def _open_year(self, year):
        self.current_year = year
        self.current_level = "month"
        self._show_month_view()

    def _show_month_view(self):
        self._clear_grid()
        y = self.current_year
        self.breadcrumb.setText(f"{y} 年 — 点击月份进入日期")
        self.back_btn.setEnabled(True)
        names = ["一月", "二月", "三月", "四月", "五月", "六月",
                 "七月", "八月", "九月", "十月", "十一月", "十二月"]
        for m in range(1, 13):
            days = sum(1 for d in self.date_map if d.year == y and d.month == m)
            if days > 0:
                btn = QPushButton(f"{m}月\n{names[m - 1]}\n{days} 天")
                btn.setStyleSheet(
                    "QPushButton { background: palette(midlight); color: palette(link);"
                    " font-size: 14px; font-weight: bold; }"
                    "QPushButton:hover { background: palette(highlight);"
                    " color: palette(highlighted-text); }")
                btn.clicked.connect(lambda checked, mo=m: self._open_month(mo))
            else:
                btn = QPushButton(f"{m}月\n{names[m - 1]}\n无数据")
                btn.setStyleSheet(
                    "QPushButton { background: palette(alternate-base);"
                    " color: palette(placeholder-text); font-size: 14px; }")
                btn.setEnabled(False)
            btn.setMinimumHeight(70)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            self.grid.addWidget(btn, (m - 1) // 4, (m - 1) % 4)
        # 12 个月撑满：4 列 × 3 行均分拉伸（原挤在顶部，下方大片空白）
        self._stretch_grid(3, 4)

    def _open_month(self, month):
        self.current_month = month
        self.current_level = "day"
        self._show_day_view()

    def _show_day_view(self):
        self._clear_grid()
        y, m = self.current_year, self.current_month
        self.breadcrumb.setText(f"{y}年{m}月 — 双击日期打开文件夹")
        self.back_btn.setEnabled(True)
        for col, wd in enumerate(["一", "二", "三", "四", "五", "六", "日"]):
            self.grid.addWidget(QLabel(wd), 0, col)
        _, days_in_month = monthrange(y, m)
        first_weekday = date(y, m, 1).weekday()
        day = 1
        for week in range(6):
            for col in range(7):
                if week == 0 and col < first_weekday:
                    continue
                if day > days_in_month:
                    break
                d = date(y, m, day)
                has = d in self.date_map
                if has:
                    folder = self.date_map[d]
                    # 统计文件数
                    fpath = os.path.join(self.app.work_dir, folder)
                    file_count = 0
                    if os.path.isdir(fpath):
                        file_count = len([f for f in os.listdir(fpath)
                                          if os.path.isfile(os.path.join(fpath, f))])
                    cell = DayCell(day, file_count)
                    cell.setMinimumHeight(52)
                    cell.clicked.connect(
                        lambda fd=folder: os.startfile(os.path.join(self.app.work_dir, fd)))
                else:
                    cell = DayCell(day)
                    cell.setMinimumHeight(52)
                self.grid.addWidget(cell, week + 1, col)
                day += 1
        # 7 列撑满；表头行不拉伸，日期行均分剩余高度
        for c in range(7):
            self.grid.setColumnStretch(c, 1)
        for r in range(1, 7):
            self.grid.setRowStretch(r, 1)
