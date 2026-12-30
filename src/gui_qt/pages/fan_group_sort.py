"""粉丝群两个列表共用的三态排序与选择恢复。"""

from gui_qt import table_sort


class GroupTableSort(table_sort.TableSort):
    def __init__(self, table, number_column, *, skip_columns=()):
        super().__init__(table, skip_columns=skip_columns)
        self.tri_state = True
        self.number_column = number_column
        self._original = []

    def attach(self, rows):
        if rows is not self.rows:
            self._original = list(rows)
        return super().attach(rows)

    def selected_number(self):
        item = self.table.item(self.table.currentRow(), self.number_column)
        return item.text() if item and item.isSelected() else ''

    def select_number(self, number, *, fallback=False):
        if number:
            for index in range(self.table.rowCount()):
                item = self.table.item(index, self.number_column)
                if item and item.text() == number:
                    self.table.selectRow(index)
                    return
        if fallback and self.table.rowCount():
            self.table.selectRow(0)
        else:
            self.table.clearSelection()

    def apply(self):
        if self._busy or not self.rows or len(self.rows) != self.table.rowCount():
            return
        number = self.selected_number()
        if self.col >= 0:
            super().apply()
        elif self._original != self.rows:
            indices = {id(row): index for index, row in enumerate(self.rows)}
            table_sort._reorder(self.table, [indices[id(row)] for row in self._original])
            self.rows[:] = self._original
        if number:
            self.select_number(number)
