"""抖音商品页（PySide6）：抖音商城分享文案 → 商品信息（无需登录）。

- 粘贴分享文案（可一次粘多条，每行一条）→ 解析全部
- 左侧商品列表（标题/价格区间/销量/商品ID/店铺ID），选中行 → 右侧主图 + 详情
- 默认解析后自动下载商品主图并保存单商品 JSON 到
  download/抖音商品/<北京时间>_<标题>_<商品ID>/（资料 / 图片分类）
- 「导出 Excel」→ 整批商品列表 xlsx（已下载的主图会插入表格）
- 「打开商品页」→ 浏览器打开抖音商城商品页

能拿到：标题 / 商品ID / 价格区间 / 销量 / 主图 / 店铺ID / 带货达人ID / 分享来源
暂拿不到（需登录态或 App）：店铺名称、SKU 规格库存、店铺全部商品列表
"""

from __future__ import annotations

import os

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication, QImage, QPixmap
from PySide6.QtWidgets import (
    QCheckBox, QFrame, QHBoxLayout, QHeaderView, QLabel, QPlainTextEdit,
    QPushButton, QSplitter, QTableWidget, QTableWidgetItem, QTextEdit,
    QVBoxLayout,
)

from gui_qt import table_sort
from gui_qt.common import post_to_main, run_bg
from gui_qt.pages.base import BasePage
from gui_qt.safe_image import ImageSafetyError, image_qimage, image_qpixmap
from gui_qt.toolbox_common import ToolSectionCard
from platforms import douyin_shop as ds

_PREVIEW_W = 260
_PREVIEW_H = 260


def _center(text):
    it = QTableWidgetItem(str(text))
    it.setTextAlignment(Qt.AlignCenter)
    return it


class DouyinShopPage(BasePage):
    def __init__(self, app):
        super().__init__(app)
        self._products: list[ds.DouyinProduct] = []
        self._busy = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        # ---- 输入区 ----
        top = QFrame()
        top.setProperty("variant", "card")
        tv = QVBoxLayout(top)
        tv.setContentsMargins(12, 10, 12, 10)
        tv.setSpacing(6)

        self.input_edit = QPlainTextEdit()
        self.input_edit.setPlaceholderText(
            "把抖音商城分享文案整段粘到这里（可多行，一行一条）\n"
            "例：【抖音商城】https://v.douyin.com/xxxx/ 【封茗囧菌】2026.6.7生日会周边...")
        self.input_edit.setFixedHeight(72)
        tv.addWidget(self.input_edit)

        row = QHBoxLayout()
        self.parse_btn = QPushButton("解析全部")
        self.parse_btn.setStyleSheet(
            "background: palette(highlight); color: palette(highlighted-text); padding: 6px 16px; border-radius: 4px;")
        self.parse_btn.clicked.connect(self._do_parse)
        row.addWidget(self.parse_btn)

        self.autosave_cb = QCheckBox("解析后自动下载主图并保存 JSON")
        self.autosave_cb.setChecked(True)
        self.autosave_cb.setToolTip("按商品 ID 归档到抖音商品目录，资料与主图分类保存，已有旧目录继续复用")
        row.addWidget(self.autosave_cb)

        row.addStretch(1)

        self.export_btn = QPushButton("导出 Excel")
        self.export_btn.setEnabled(False)
        self.export_btn.setToolTip("把当前商品列表导出为 xlsx（已下载的主图会插入表格）")
        self.export_btn.clicked.connect(self._do_export)
        row.addWidget(self.export_btn)

        open_dir_btn = QPushButton("打开保存目录")
        open_dir_btn.setToolTip("打开 download/抖音商品/")
        open_dir_btn.clicked.connect(self._open_dir)
        row.addWidget(open_dir_btn)

        clear_btn = QPushButton("清空")
        clear_btn.clicked.connect(self._clear)
        row.addWidget(clear_btn)
        tv.addLayout(row)
        layout.addWidget(top)

        # ---- 左列表 + 右详情 ----
        splitter = QSplitter(Qt.Horizontal)

        left_card = ToolSectionCard("商品列表", "选中一行查看右侧详情")
        left_card.layout().setContentsMargins(12, 12, 12, 12)
        lv = left_card.content_layout
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["商品标题", "价格区间", "销量", "商品ID", "店铺ID"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._on_select)
        # 表头排序：与 self._products 同步重排，currentRow 仍能反查商品
        self._sorter = table_sort.install(self.table, skip_columns=())
        lv.addWidget(self.table, 1)
        splitter.addWidget(left_card)

        right_card = ToolSectionCard("商品详情")
        right_card.layout().setContentsMargins(12, 12, 12, 12)
        rv = right_card.content_layout
        rv.setSpacing(6)
        self.preview = QLabel("（选中商品后显示主图）")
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
        self.open_btn.setToolTip("用浏览器打开抖音商城商品页（分享链在网页端只给预览，完整详情需 App）")
        self.open_btn.clicked.connect(self._open_detail)
        btn_row.addWidget(self.open_btn)
        self.copy_btn = QPushButton("复制链接")
        self.copy_btn.setEnabled(False)
        self.copy_btn.setToolTip("复制商品链接，粘到抖音 App 里打开即可看到店铺与详情图")
        self.copy_btn.clicked.connect(self._copy_link)
        btn_row.addWidget(self.copy_btn)
        self.folder_btn = QPushButton("打开该商品目录")
        self.folder_btn.setEnabled(False)
        self.folder_btn.clicked.connect(self._open_product_dir)
        btn_row.addWidget(self.folder_btn)
        btn_row.addStretch(1)
        rv.addLayout(btn_row)
        splitter.addWidget(right_card)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)

        self.status_label = QLabel("粘贴分享文案 → 解析全部")
        self.status_label.setStyleSheet("color: palette(placeholder-text);")
        layout.addWidget(self.status_label)

    # ---------- 合并页接口 ----------
    def embed_input(self):
        """被「购物解析」合并页接管输入时调用：收起自带的输入框与解析按钮。"""
        self.input_edit.hide()
        self.parse_btn.hide()

    def submit_text(self, text: str):
        """合并页识别出抖音商城链接后调用：走原有解析流程（支持多行）。"""
        self.input_edit.setPlainText(text or "")
        self._do_parse()

    def _set_busy(self, busy: bool, text: str = ""):
        self._busy = busy
        self.parse_btn.setEnabled(not busy)
        self.export_btn.setEnabled((not busy) and bool(self._products))
        if text:
            self.status_label.setText(text)

    def _selected(self) -> ds.DouyinProduct | None:
        row = self.table.currentRow()
        if 0 <= row < len(self._products):
            return self._products[row]
        return None

    # ---------- 解析 ----------
    def _do_parse(self):
        text = self.input_edit.toPlainText().strip()
        if not text:
            self.status_label.setText("请先粘贴抖音商城分享文案")
            return
        if self._busy:
            return
        autosave = self.autosave_cb.isChecked()
        self._set_busy(True, "正在解析...")

        def prog(msg):
            post_to_main(self.status_label.setText, f"{msg}")

        def work():
            products, errs = ds.parse_many(text, progress=prog)
            save_stats = {"saved": 0, "images": 0, "failed": 0}
            if autosave:
                for i, p in enumerate(products, 1):
                    prog(f"保存第 {i}/{len(products)} 个商品...")
                    try:
                        saved = ds.save_product(p)
                        save_stats["saved"] += int(saved["saved"])
                        save_stats["images"] += int(saved["image_saved"])
                        if saved["failures"]:
                            save_stats["failed"] += 1
                            errs.extend((p.title[:60], failure["error"])
                                        for failure in saved["failures"])
                    except (OSError, ValueError):
                        save_stats["failed"] += 1
                        errs.append((p.title[:60], "商品资料保存失败，请检查保存目录后重试"))
            return products, errs, save_stats

        def done(result, err):
            self._set_busy(False)
            if err:
                self.status_label.setText(f"解析失败：{err}")
                return
            products, errs, save_stats = result
            self._products = products
            self._fill_table()
            if products:
                self.table.selectRow(0)
            parts = []
            if products:
                parts.append(f"成功 {len(products)} 条")
            if errs:
                parts.append(f"失败 {len(errs)} 条：" +
                             "；".join(f"{src} → {msg}" for src, msg in errs[:3]))
            self.status_label.setText("".join(parts) or " 没找到抖音链接")
            if products:
                saved = (f"，资料 {save_stats['saved']} 件 / 主图 {save_stats['images']} 张"
                         if autosave else "")
                self.app.toast(f"解析完成：{len(products)} 个商品{saved}",
                               "warning" if save_stats["failed"] else "success")
            else:
                self.app.toast("没有解析出商品，请检查分享文案", "warning")

        run_bg(work, done)

    def _fill_table(self):
        self._sorter.attach(self._products)
        self.table.setRowCount(len(self._products))
        for r, p in enumerate(self._products):
            it = QTableWidgetItem(p.title)
            it.setToolTip(p.title)
            self.table.setItem(r, 0, it)
            price_item = _center(p.price_text)
            if p.min_price > 0 or p.max_price > 0:  # 「¥9.90 ~ ¥19.90」→ 数值排序键
                price_item.setData(table_sort.SORT_KEY_ROLE,
                                   min(p.min_price, p.max_price))
            self.table.setItem(r, 1, price_item)
            self.table.setItem(r, 2, _center(p.sales))
            self.table.setItem(r, 3, _center(p.product_id or "-"))
            self.table.setItem(r, 4, _center(p.shop_id or "-"))
        self.export_btn.setEnabled(bool(self._products))
        self._sorter.apply()

    # ---------- 选中行 → 详情 ----------
    def _on_select(self):
        p = self._selected()
        if not p:
            self.open_btn.setEnabled(False)
            self.copy_btn.setEnabled(False)
            self.folder_btn.setEnabled(False)
            return
        self.open_btn.setEnabled(bool(p.detail_url))
        self.copy_btn.setEnabled(bool(p.share_url or p.detail_url))
        self.folder_btn.setEnabled(bool(p.local_dir))
        self.detail.setPlainText(self._detail_text(p))
        self._show_image(p)

    @staticmethod
    def _detail_text(p: ds.DouyinProduct) -> str:
        lines = [
            f"商品标题：{p.title or '-'}",
            f"价格区间：{p.price_text}",
            f"销量：{p.sales}",
            f"商品ID：{p.product_id or '-'}",
            f"店铺ID：{p.shop_id or '-'}",
            f"带货达人ID：{p.kol_id or '-'}",
            f"分享来源：{p.enter_from or '-'}"
            + (f"（客户端 {p.app_version}）" if p.app_version else ""),
            f"分享账号：{p.sec_author_id or '-'}",
            f"商品页：{p.detail_url or '-'}",
            f"主图链接：{p.main_image or '-'}",
            f"采集时间：{p.parsed_at or '-'}",
            "",
            "提示：抖音对非 App 打开的分享链只返回「商品预览」数据，",
            "所以店铺名称、SKU 规格、详情图需要点「复制链接」粘到抖音 App 里查看。",
        ]
        if p.local_dir:
            lines.append(f"本地目录：{p.local_dir}")
        return "\n".join(lines)

    def _show_image(self, p: ds.DouyinProduct):
        # 优先用本地已下载的主图，避免重复请求
        if p.local_dir and p.image_file:
            path = os.path.join(p.local_dir, p.image_file)
            if os.path.exists(path):
                self._set_pixmap_from_file(path)
                return
        if not p.main_image:
            self.preview.setText("（该商品没有主图）")
            self.preview.setPixmap(QPixmap())
            return
        self.preview.setText("加载主图...")
        self.preview.setPixmap(QPixmap())
        want = p.product_id or p.main_image

        def work():
            data = ds.preview_image(p.main_image)
            if not data:
                return None
            try:
                return image_qimage(data, max_side=32768)
            except ImageSafetyError:
                return QImage()

        def done(data, err):
            # 用户可能已经切到别的商品了：只认当前选中的那条
            cur = self._selected()
            if cur is None or (cur.product_id or cur.main_image) != want:
                return
            if err or data is None:
                self.preview.setText("（主图加载失败）")
                return
            pm = QPixmap.fromImage(data)
            if not pm.isNull():
                self._apply_pixmap(pm)
            else:
                self.preview.setText("（主图格式不支持）")

        run_bg(work, done)

    def _set_pixmap_from_file(self, path: str):
        try:
            pm = image_qpixmap(path)
        except ImageSafetyError:
            pm = QPixmap()
        if pm.isNull():
            self.preview.setText("（主图读取失败）")
            return
        self._apply_pixmap(pm)

    def _apply_pixmap(self, pm: QPixmap):
        self.preview.setPixmap(
            pm.scaled(_PREVIEW_W - 8, _PREVIEW_H - 8,
                      Qt.KeepAspectRatio, Qt.SmoothTransformation))

    # ---------- 导出 / 打开 ----------
    def _do_export(self):
        if not self._products or self._busy:
            return
        products = list(self._products)
        self._set_busy(True, "正在导出 Excel...")

        def work():
            return ds.export_products_xlsx(products)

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
        try:
            os.startfile(str(ds.shop_dir()))
        except Exception:
            self.app.toast("目录尚未创建（先完成一次解析）", "info")

    def _open_product_dir(self):
        p = self._selected()
        if not p or not p.local_dir:
            return
        try:
            os.startfile(str(ds.product_dir(p, create=False)))
        except Exception:
            self.app.toast("该商品目录不存在", "info")

    def _open_detail(self):
        p = self._selected()
        if p and p.detail_url:
            QDesktopServices.openUrl(QUrl(p.detail_url))

    def _copy_link(self):
        p = self._selected()
        if not p:
            return
        link = p.share_url or p.detail_url
        QGuiApplication.clipboard().setText(link)
        self.status_label.setText("链接已复制 → 粘到抖音 App 打开可看店铺与详情图")
        self.app.toast("链接已复制，粘到抖音 App 里打开即可看完整详情", "success")

    def _clear(self):
        if self._busy:
            return
        self.input_edit.clear()
        self._products = []
        self.table.setRowCount(0)
        self.detail.clear()
        self.preview.setPixmap(QPixmap())
        self.preview.setText("（选中商品后显示主图）")
        self.open_btn.setEnabled(False)
        self.copy_btn.setEnabled(False)
        self.folder_btn.setEnabled(False)
        self.export_btn.setEnabled(False)
        self.status_label.setText("粘贴分享文案 → 解析全部")
