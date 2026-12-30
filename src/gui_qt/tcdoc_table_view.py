"""腾讯文档单页的稀疏展示模型；数据读取由页面调用既有用例。"""

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtWidgets import QTableView


class SheetPageModel(QAbstractTableModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.columns = []
        self.rows = {}
        self.count = 0
        self.offset = 0

    def reset_page(self, columns, count, offset):
        self.beginResetModel()
        self.columns = list(columns)
        self.count, self.offset = count, offset
        self.rows = {}
        self.endResetModel()

    def add_rows(self, offset, rows):
        first, last = self.count, -1
        for index, row in enumerate(rows, offset - self.offset):
            if 0 <= index < self.count:
                self.rows[index] = row
                first, last = min(first, index), max(last, index)
        if last >= first:
            if self.columns:
                self.dataChanged.emit(self.index(first, 0),
                    self.index(last, len(self.columns) - 1),
                    [Qt.DisplayRole, Qt.ToolTipRole, Qt.UserRole])
            self.headerDataChanged.emit(Qt.Vertical, first, last)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else self.count

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or not (0 <= index.column() < len(self.columns)):
            return None
        row = self.rows.get(index.row())
        if row is None:
            return "" if role == Qt.DisplayRole else None
        value = row['values'].get(self.columns[index.column()], '') or ''
        if role == Qt.DisplayRole:
            return value.replace('\n', ' / ')[:200]
        if role == Qt.ToolTipRole:
            return value[:1500]
        if role == Qt.UserRole:
            return row['row_no']
        return None

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role != Qt.DisplayRole:
            return None
        if orientation == Qt.Horizontal:
            return self.columns[section] if 0 <= section < len(self.columns) else None
        row = self.rows.get(section)
        return str(row['row_no']) if row else ''


class SheetTableView(QTableView):
    """沿用原生绘制/选择/滚动，仅通知可视行发生变化。"""
    visibleRowsChanged = Signal()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.visibleRowsChanged.emit()

    def showEvent(self, event):
        super().showEvent(event)
        self.visibleRowsChanged.emit()
