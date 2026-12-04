"""B站小店页（PySide6）：分享短链 / UP主 UID → 小店信息 + 商品列表。

- 顶部粘贴 b23.tv 短链、mall.bilibili.com 小店链接、space 主页或纯 UID
- 可选排序：综合 / 销量 / 价格 / 新品
- 左侧商品列表，选中行 → 右侧封面 + 详情
- 查询后逐商品归档资料与封面，店铺汇总保存到 _店铺（复用已有旧店铺目录）
- 「导出 Excel」→ 商品列表 xlsx；「打开保存目录」直达落盘目录

游客即可查询（仅需 B站访客 buvid，不要求登录）。
"""

from __future__ import annotations

import os

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication, QImage, QPixmap
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QPushButton, QSplitter, QTableWidget, QTableWidgetItem, QTextEdit,
    QVBoxLayout,
)

from gui_qt import table_sort
from gui_qt.common import post_to_main, run_bg
from gui_qt.pages.base import BasePage
from gui_qt.safe_image import ImageSafetyError, image_qimage, image_qpixmap
from gui_qt.toolbox_common import ToolSectionCard
from platforms import bili_shop as bs

_PREVIEW_W = 240
_PREVIEW_H = 240
_AVATAR_W = 56


def _center(text):
    it = QTableWidgetItem(str(text))
    it.setTextAlignment(Qt.AlignCenter)
    return it


class BiliShopPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self._shop: bs.BiliShop | None = None
        self._busy = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        top = QFrame()
        top.setProperty("variant", "card")
        tv = QVBoxLayout(top)
        tv.setContentsMargins(12, 10, 12, 10)
        tv.setSpacing(6)

        row = QHBoxLayout()
        self.input_edit = QLineEdit()
        self.input_edit.setPlaceholderText(
            "粘贴 b23.tv 小店短链 / mall.bilibili.com 小店链接 / space.bilibili.com/1467772")
        self.input_edit.returnPressed.connect(self._do_parse)
        row.addWidget(self.input_edit, 1)

        self.sort_box = QComboBox()
        for key, label in bs.SORT_LABELS.items():
            self.sort_box.addItem(label, key)
        self.sort_box.setFixedWidth(80)
        row.addWidget(self.sort_box)

        self.parse_btn = QPushButton("解析")
        self.parse_btn.setStyleSheet(
            "background: palette(highlight); color: palette(highlighted-text); padding: 6px 16px; border-radius: 4px;")
        self.parse_btn.clicked.connect(self._do_parse)
        row.addWidget(self.parse_btn)
        tv.addLayout(row)

        info_row = QHBoxLayout()
        self.avatar_label = QLabel()
        self.avatar_label.setFixedSize(_AVATAR_W, _AVATAR_W)
        self.avatar_label.setStyleSheet(
            "QLabel { background: palette(alternate-base); border: 1px solid palette(shadow); border-radius: 28px; }")
        self.avatar_label.setAlignment(Qt.AlignCenter)
        info_row.addWidget(self.avatar_label)

        self.shop_info = QLabel("尚未解析小店")
        self.shop_info.setStyleSheet("color: palette(text);")
        self.shop_info.setTextFormat(Qt.RichText)
        info_row.addWidget(self.shop_info, 1)

        self.export_btn = QPushButton("导出 Excel")
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self._do_export)
        info_row.addWidget(self.export_btn)

        self.dir_btn = QPushButton("打开保存目录")
        self.dir_btn.setEnabled(False)
        self.dir_btn.clicked.connect(self._open_dir)
        info_row.addWidget(self.dir_btn)

        clear_btn = QPushButton("清空")
        clear_btn.clicked.connect(self._clear)
        info_row.addWidget(clear_btn)
        tv.addLayout(info_row)
        layout.addWidget(top)

        splitter = QSplitter(Qt.Horizontal)

        left_card = ToolSectionCard("商品列表", "选中一行查看右侧详情")
        left_card.layout().setContentsMargins(12, 12, 12, 12)
        lv = left_card.content_layout
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["商品标题", "价格", "商品ID", "来源"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for i in range(1, 4):
            self.table.horizontalHeader().setSectionResizeMode(i, QHeaderView.ResizeToContents)
        self.table.itemSelectionChanged.connect(self._on_select)
        # 表头排序：与 self._shop.items 同步重排，currentRow 仍能反查商品
        self._sorter = table_sort.install(self.table, skip_columns=())
        lv.addWidget(self.table, 1)
        splitter.addWidget(left_card)

        right_card = ToolSectionCard("商品详情")
        right_card.layout().setContentsMargins(12, 12, 12, 12)
        rv = right_card.content_layout
        rv.setSpacing(6)
        self.preview = QLabel("（选中商品后显示封面）")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setFixedSize(_PREVIEW_W, _PREVIEW_H)
        self.preview.setStyleSheet(
            "QLabel { background: palette(alternate-base); border: 1px solid palette(shadow); border-radius: 6px; color: palette(placeholder-text); }")
        rv.addWidget(self.preview, 0, Qt.AlignHCenter)

        self.detail = QTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setPlaceholderText("商品字段详情")
        rv.addWidget(self.detail, 1)

        btn_row = QHBoxLayout()
        self.open_btn = QPushButton("打开商品页")
        self.open_btn.setEnabled(False)
        self.open_btn.clicked.connect(self._open_item)
        btn_row.addWidget(self.open_btn)
        self.copy_btn = QPushButton("复制商品ID")
        self.copy_btn.setEnabled(False)
        self.copy_btn.clicked.connect(self._copy_item_id)
        btn_row.addWidget(self.copy_btn)
        btn_row.addStretch(1)
        rv.addLayout(btn_row)
        splitter.addWidget(right_card)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)

        self.status_label = QLabel("粘贴 B站小店链接或 UP主 UID → 解析")
        self.status_label.setStyleSheet("color: palette(placeholder-text);")
        layout.addWidget(self.status_label)

    # ---------- 合并页接口 ----------
    def embed_input(self):
        """被「购物解析」合并页接管输入时调用：收起自带的输入框与解析按钮。"""
        self.input_edit.hide()
        self.parse_btn.hide()

    def submit_text(self, text: str):
        """合并页识别出 B站小店链接/UID 后调用：走原有解析流程。"""
        self.input_edit.setText((text or "").strip())
        self._do_parse()

    # ---------- 状态 ----------
    def _set_busy(self, busy: bool, text: str = ""):
        self._busy = busy
        self.sort_box.setEnabled(not busy)
        self.parse_btn.setEnabled(not busy)
        self.export_btn.setEnabled((not busy) and bool(self._shop and self._shop.items))
        if text:
            self.status_label.setText(text)

    def _selected(self) -> bs.BiliShopItem | None:
        if not self._shop:
            return None
        row = self.table.currentRow()
        if 0 <= row < len(self._shop.items):
            return self._shop.items[row]
        return None

    # ---------- 解析 ----------
    def _do_parse(self):
        if self._busy:
            return
        text = self.input_edit.text().strip()
        if not text:
            self.status_label.setText("请先粘贴 B站小店链接或 UP主 UID")
            return
        sort = self.sort_box.currentData() or "total_rank"
        self._set_busy(True, "正在解析...")

        def prog(msg):
            post_to_main(self.status_label.setText, f"{msg}")

        def work():
            shop = bs.fetch_shop(text, sort=sort, progress=prog)
            archived = bs.save_shop_items(shop, progress=prog)
            path = bs.save_shop_json(shop)
            return shop, path, archived

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"解析失败：{err}")
                self.app.toast(f"解析失败：{err}"[:100], "warning")
                return
            shop, path, archived = result
            self._shop = shop
            self._fill_table()
            self._fill_shop_info()
            if shop.items:
                self.table.selectRow(0)
            self.export_btn.setEnabled(bool(shop.items))
            self.dir_btn.setEnabled(True)
            if shop.items:
                self.status_label.setText(
                    f"{shop.name or shop.mid}：{len(shop.items)} 件商品，"
                    f"资料 {archived['saved']} 件 / 封面 {archived['images']} 张"
                    + (f"，部分失败 {archived['failed']} 件" if archived["failed"] else ""))
                self.app.toast(f"解析完成：{len(shop.items)} 件商品",
                               "warning" if archived["failed"] else "success")
            else:
                self.status_label.setText(
                    f"{shop.name or shop.mid}：该排序下没有商品，换「综合」或「价格」再试")
                self.app.toast("该排序下没有商品", "warning")
            if shop.avatar:
                self._load_image(shop.avatar, self.avatar_label, "_avatar")

        run_bg(work, done)

    def _fill_shop_info(self):
        s = self._shop
        if not s:
            self.shop_info.setText("尚未解析小店")
            return
        parts = [f"<b>{s.name or '未命名小店'}</b>"]
        meta = [f"UID {s.mid}"]
        if s.fans:
            meta.append(f"粉丝 {s.fans}")
        if s.item_count_text:
            meta.append(f"商品 {s.item_count_text}")
        meta.append(f"排序 {bs.SORT_LABELS.get(s.sort, s.sort)}")
        parts.append(" · ".join(meta))
        self.shop_info.setText("<br>".join(parts))

    def _fill_table(self):
        items = self._shop.items if self._shop else []
        self._sorter.attach(items)
        self.table.setRowCount(len(items))
        for r, it in enumerate(items):
            t = QTableWidgetItem(it.title)
            t.setToolTip(it.title)
            self.table.setItem(r, 0, t)
            price_item = _center(it.price_text)
            try:  # 「¥19.90」文本解析不出数字 → 用数值排序键
                price_item.setData(table_sort.SORT_KEY_ROLE,
                                   float(str(it.price).replace(",", "")))
            except (TypeError, ValueError):
                pass
            self.table.setItem(r, 1, price_item)
            self.table.setItem(r, 2, _center(it.item_id or "-"))
            self.table.setItem(r, 3, _center(it.source or "-"))
        self.export_btn.setEnabled(bool(items))
        self._sorter.apply()

    # ---------- 选中 ----------
    def _on_select(self):
        it = self._selected()
        if not it:
            self.open_btn.setEnabled(False)
            self.copy_btn.setEnabled(False)
            return
        self.open_btn.setEnabled(bool(it.card_url))
        self.copy_btn.setEnabled(bool(it.item_id))
        lines = [
            f"商品标题：{it.title or '-'}",
            f"价格：{it.price_text}",
            f"商品ID：{it.item_id or '-'}",
            f"来源：{it.source or '-'}",
        ]
        if it.sub_title:
            lines.append(f"副标题：{it.sub_title}")
        lines += [
            f"上架状态：{'已售罄' if it.sell_out else '在售'}",
            f"封面链接：{it.cover or '-'}",
            f"商品链接：{it.card_url or '-'}",
            "",
            "提示：B站小店商品页可能要求 App 打开，网页端仅作跳转。",
            "当前来源仅提供封面，未提供 SKU 规格或详情图。",
        ]
        self.detail.setPlainText("\n".join(lines))
        if it.local_dir and it.image_file:
            try:
                pm = image_qpixmap(os.path.join(it.local_dir, it.image_file))
            except ImageSafetyError:
                pm = QPixmap()
            if not pm.isNull():
                self.preview.setPixmap(pm.scaled(_PREVIEW_W - 8, _PREVIEW_H - 8,
                                                Qt.KeepAspectRatio, Qt.SmoothTransformation))
                return
        if it.cover:
            self._load_image(it.cover, self.preview, f"_item:{it.item_id}", scaled=True)
        else:
            self.preview.setPixmap(QPixmap())
            self.preview.setText("（该商品没有封面）")

    # ---------- 图片 ----------
    def _load_image(self, url: str, label: QLabel, want: str, scaled: bool = False):
        if scaled:
            label.setText("加载封面...")
            label.setPixmap(QPixmap())

        def work():
            data = bs.preview_image(url)
            if not data:
                return None
            try:
                return image_qimage(data, max_side=32768)
            except ImageSafetyError:
                return QImage()

        def done(data, err):
            if scaled:
                cur = self._selected()
                if cur is None or f"_item:{cur.item_id}" != want:
                    return
            if err or data is None:
                if scaled:
                    label.setText("（封面加载失败）")
                return
            pm = QPixmap.fromImage(data)
            if pm.isNull():
                if scaled:
                    label.setText("（封面格式不支持）")
                return
            if scaled:
                label.setPixmap(pm.scaled(_PREVIEW_W - 8, _PREVIEW_H - 8,
                                          Qt.KeepAspectRatio, Qt.SmoothTransformation))
            else:
                label.setPixmap(pm.scaled(_AVATAR_W - 4, _AVATAR_W - 4,
                                          Qt.KeepAspectRatioByExpanding,
                                          Qt.SmoothTransformation))

        run_bg(work, done)

    # ---------- 导出 / 打开 ----------
    def _do_export(self):
        if not self._shop or not self._shop.items or self._busy:
            return
        shop = self._shop
        self._set_busy(True, "正在导出 Excel...")

        def work():
            return bs.export_items_xlsx(shop)

        def done(path, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"导出失败：{err}")
                self.app.toast(f"导出失败：{err}", "warning")
                return
            self.status_label.setText(f"已导出：{path}")
            self.app.toast(f"已导出 {os.path.basename(str(path))}", "success")

        run_bg(work, done)

    def _open_dir(self):
        if not self._shop:
            return
        try:
            os.startfile(str(bs.shop_subdir(self._shop)))
        except Exception:
            self.app.toast("保存目录不存在（先完成一次解析）", "info")

    def _open_item(self):
        it = self._selected()
        if it and it.card_url:
            QDesktopServices.openUrl(QUrl(it.card_url))

    def _copy_item_id(self):
        it = self._selected()
        if not it or not it.item_id:
            return
        QGuiApplication.clipboard().setText(it.item_id)
        self.status_label.setText(f"已复制商品 ID：{it.item_id}")
        self.app.toast("商品 ID 已复制", "success")

    def _clear(self):
        if self._busy:
            return
        self.input_edit.clear()
        self._shop = None
        self.table.setRowCount(0)
        self.detail.clear()
        self.preview.setPixmap(QPixmap())
        self.preview.setText("（选中商品后显示封面）")
        self.avatar_label.setPixmap(QPixmap())
        self.shop_info.setText("尚未解析小店")
        self.open_btn.setEnabled(False)
        self.copy_btn.setEnabled(False)
        self.export_btn.setEnabled(False)
        self.dir_btn.setEnabled(False)
        self.status_label.setText("粘贴 B站小店链接或 UP主 UID → 解析")
