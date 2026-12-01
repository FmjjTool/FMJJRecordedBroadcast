"""校对工作台的纯展示层级导航；不读取来源、不建立映射、不持久化。"""

from __future__ import annotations

import copy

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QHeaderView, QLineEdit, QSizePolicy, QStyledItemDelegate,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)


class _ReadableTreeDelegate(QStyledItemDelegate):
    """只让树布局镜像，文字与混排 ID 始终按正常方向绘制。"""

    def __init__(self, mirrored: bool, parent=None):
        super().__init__(parent)
        self._mirrored = mirrored

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.direction = Qt.LeftToRight
        horizontal = Qt.AlignRight if self._mirrored else Qt.AlignLeft
        option.displayAlignment = horizontal | Qt.AlignVCenter


class ProofreadHierarchy(QWidget):
    """接收已准备的节点 DTO，只发出用户定位到的 payload。

    节点 id 在本树内必须唯一；文本与名称不参与身份判断。set_nodes
    不自动选首项，未提供 selected_id 时清空选择。select_node 遇到
    不存在的 id 时保留当前选择；notify=True 时仅发出一次定位通知。
    """

    selected = Signal(dict)

    def __init__(self, title, *, mirrored=False, parent=None):
        super().__init__(parent)
        self._items: dict[str, QTreeWidgetItem] = {}
        self._payloads: dict[str, dict] = {}
        self._search_values: dict[str, str] = {}
        self._expanded_before_filter: set[str] | None = None
        self.setMinimumWidth(144)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setAccessibleName(str(title))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.search = QLineEdit(self)
        self.search.setPlaceholderText(f"搜索{title}")
        self.search.setAccessibleName(f"搜索{title}")
        self.search.setClearButtonEnabled(True)
        self.search.setLayoutDirection(Qt.LeftToRight)
        self.search.setMinimumWidth(0)
        layout.addWidget(self.search)

        self.tree = QTreeWidget(self)
        self.tree.setAccessibleName(str(title))
        self.tree.setColumnCount(1)
        self.tree.setHeaderHidden(True)
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tree.setUniformRowHeights(True)
        self.tree.setIndentation(16)
        self.tree.setTextElideMode(Qt.ElideMiddle)
        self.tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.setLayoutDirection(Qt.RightToLeft if mirrored else Qt.LeftToRight)
        self.tree.setItemDelegate(_ReadableTreeDelegate(bool(mirrored), self.tree))
        layout.addWidget(self.tree, 1)
        # 共享 table_columns 会在紧邻树的操作行挂载列宽按钮。
        self.actions = QHBoxLayout()
        self.actions.setContentsMargins(0, 0, 0, 0)
        self.actions.addStretch(1)
        layout.addLayout(self.actions)
        self.search.textChanged.connect(self._filter)
        self.tree.currentItemChanged.connect(self._current_changed)

    def set_nodes(self, nodes, selected_id=""):
        """替换展示节点且保持静默；无效/重复身份在改树前报错。"""
        identities: set[str] = set()

        def prepare(branch):
            prepared = []
            for node in branch:
                identity = node.get("id")
                if not isinstance(identity, str) or not identity:
                    raise ValueError("层级导航节点必须有非空字符串 id")
                if identity in identities:
                    raise ValueError(f"层级导航节点 id 重复：{identity}")
                identities.add(identity)
                payload = node.get("payload", {})
                if not isinstance(payload, dict):
                    raise TypeError("层级导航节点 payload 必须为字典")
                prepared.append({
                    "id": identity,
                    "text": str(node.get("text", identity)),
                    "detail": str(node.get("detail") or ""),
                    "payload": copy.deepcopy(payload),
                    "children": prepare(node.get("children") or []),
                })
            return prepared

        prepared = prepare(nodes)
        with QSignalBlocker(self.tree):
            self.tree.setUpdatesEnabled(False)
            try:
                self.tree.clear()
                self._items.clear()
                self._payloads.clear()
                self._search_values.clear()
                self._expanded_before_filter = None

                def append(branch, parent):
                    for node in branch:
                        identity = node["id"]
                        item = QTreeWidgetItem(parent, [node["text"]])
                        item.setData(0, Qt.UserRole, identity)
                        detail = node["detail"]
                        tooltip = node["text"]
                        if detail and detail != tooltip:
                            tooltip += "\n" + detail
                        item.setToolTip(0, tooltip)
                        self._items[identity] = item
                        self._payloads[identity] = node["payload"]
                        self._search_values[identity] = " ".join(
                            (node["text"], detail, identity)
                        ).casefold()
                        append(node["children"], item)

                append(prepared, self.tree)
                self.tree.expandToDepth(0)
                item = self._items.get(selected_id)
                self.tree.setCurrentItem(item)
                if item is not None:
                    self._expand_parents(item)
                    if item.childCount():
                        item.setExpanded(True)
                self._filter(self.search.text())
                if item is not None and not item.isHidden():
                    self.tree.scrollToItem(item)
            finally:
                self.tree.setUpdatesEnabled(True)

    def select_node(self, identity, *, notify=False):
        """按唯一 id 静默定位；目标被搜索隐藏时先清除搜索。"""
        item = self._items.get(identity)
        if item is None:
            return
        with QSignalBlocker(self.tree):
            if item.isHidden():
                self.search.clear()
            self._expand_parents(item)
            self.tree.setCurrentItem(item)
            self.tree.scrollToItem(item)
        if notify:
            self.selected.emit(self.current_payload())

    def current_payload(self) -> dict:
        """返回副本，调用方不能借导航状态修改传入的 DTO。"""
        item = self.tree.currentItem()
        identity = item.data(0, Qt.UserRole) if item is not None else ""
        return copy.deepcopy(self._payloads.get(identity, {}))

    @staticmethod
    def _expand_parents(item):
        parent = item.parent()
        while parent is not None:
            parent.setExpanded(True)
            parent = parent.parent()

    def _current_changed(self, _current, _previous):
        self.selected.emit(self.current_payload())

    def _filter(self, text):
        terms = str(text).casefold().split()
        with QSignalBlocker(self.tree):
            if terms and self._expanded_before_filter is None:
                self._expanded_before_filter = {
                    identity for identity, item in self._items.items() if item.isExpanded()
                }

            def apply(item, ancestor_matches=False):
                identity = item.data(0, Qt.UserRole)
                own_match = bool(terms) and all(
                    term in self._search_values.get(identity, "") for term in terms
                )
                branch_matches = ancestor_matches or own_match
                child_visible = False
                for index in range(item.childCount()):
                    child_visible = apply(item.child(index), branch_matches) or child_visible
                visible = not terms or branch_matches or child_visible
                item.setHidden(not visible)
                if terms and visible and item.childCount():
                    item.setExpanded(True)
                return visible

            for index in range(self.tree.topLevelItemCount()):
                apply(self.tree.topLevelItem(index))
            if not terms and self._expanded_before_filter is not None:
                for identity, item in self._items.items():
                    item.setExpanded(identity in self._expanded_before_filter)
                self._expanded_before_filter = None
