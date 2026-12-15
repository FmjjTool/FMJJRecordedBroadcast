"""抖音和 B站小店的列表共用勾选与手动入库交互。"""
from threading import Event

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QPushButton, QTableWidgetItem

from gui_qt.common import post_to_main, run_bg
from gui_qt.pages.base import BasePage


class ShoppingListPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self._cancel = Event()
        self.cancel_btn = QPushButton("停止", self)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._stop_save)

    def _add_check(self, row):
        check = QTableWidgetItem()
        check.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable)
        check.setCheckState(Qt.Unchecked)
        self.table.setItem(row, self.table.columnCount() - 1, check)

    def checked_rows(self):
        column = self.table.columnCount() - 1
        return [r for r in range(self.table.rowCount())
                if self.table.item(r, column).checkState() == Qt.Checked]

    def set_checks(self, checked):
        column = self.table.columnCount() - 1
        for row in range(self.table.rowCount()):
            self.table.item(row, column).setCheckState(Qt.Checked if checked else Qt.Unchecked)

    def selected_products(self):
        rows = self.checked_rows()
        if not rows and self._selected() is not None:
            rows = [self.table.currentRow()]
        products = [self._sorter.rows[row] for row in rows]
        return list({getattr(p, self.id_field): p for p in products}.values())

    def _stop_save(self):
        self._cancel.set()
        self.cancel_btn.setEnabled(False)
        self.status_label.setText("正在停止，已保存的商品会保留")

    def shutdown(self):
        self._cancel.set()
        super().shutdown()

    def save_selection(self):
        products = self.selected_products()
        if self._busy or not products:
            return
        self._cancel.clear()
        self._set_busy(True, "正在入库…")
        self.cancel_btn.setEnabled(True)

        def log(message):
            post_to_main(self.status_label.setText, message)

        def done(result, err):
            self.cancel_btn.setEnabled(False)
            self._set_busy(False)
            if err:
                self.status_label.setText("入库失败，请检查商品资料和保存目录")
                return
            saved, failed, missing, summary = result
            for product in self._sorter.rows:
                item = saved.get(getattr(product, self.id_field))
                if item:
                    product.local_dir, product.image_file = item.local_dir, item.image_file
            message = ("已停止，" if self._cancel.is_set() else "") + f"已入库 {len(saved)} 件"
            if failed:
                message += f"，{failed} 件入库失败"
            if missing:
                message += f"，{missing} 件图片未保存"
            if not summary and saved and not self._cancel.is_set():
                message += "，店铺清单未更新"
            if hasattr(self, "dir_btn") and summary:
                self.dir_btn.setEnabled(True)
            self.status_label.setText(message)
            self._on_select()

        run_bg(lambda: self._archive(products, log, self._cancel), done, owner=self)
