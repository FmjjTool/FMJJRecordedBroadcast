"""刷题页主题适配：沿用宿主 palette()/theme 色板，补齐刷题工作台所用样式选择器。"""
from __future__ import annotations

import re

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QLinearGradient, QPainter
from PySide6.QtWidgets import QPushButton, QWidget

from gui_qt import theme as _host_theme

_FONT_PX_RE = re.compile(r"font-size:\s*(\d+)px")


def color(name: str) -> str:
    return _host_theme.color(name)


def is_dark() -> bool:
    return _host_theme.is_dark()


def current_theme() -> str:
    return "dark" if is_dark() else "light"


def repolish(widget):
    if widget is None or not hasattr(widget, 'setStyleSheet'):
        return
    try:
        widget.style().unpolish(widget)
        widget.style().polish(widget)
    except Exception:
        pass
    widget.update()


def set_variant(button, variant: str):
    button.setProperty("variant", variant)
    repolish(button)


def _extra_template() -> str:
    return """
QLabel[role="pageTitle"] { font-size: 23px; font-weight: bold; color: palette(text); background: transparent; }
QLabel[role="dialogTitle"] { font-size: 14px; font-weight: bold; color: palette(text); background: transparent; }
QLabel[role="fieldLabel"] { font-size: 12px; color: palette(window-text); background: transparent; }
QLabel[role="chip"] { background-color: palette(alternate-base); border-radius: 10px; padding: 3px 10px;
                      color: palette(window-text); font-size: 12px; }
QLabel[role="chipPrimary"] { background-color: palette(midlight); border-radius: 10px; padding: 3px 10px;
                             color: palette(link); font-size: 12px; font-weight: bold; }
QLabel[role="typeBadge"] { background-color: palette(midlight); color: palette(link);
                           border-radius: 10px; padding: 3px 10px; font-size: 12px; font-weight: bold; }
QLabel[role="timer"] { background-color: @WARNING_SOFT@; color: @WARNING@; border-radius: 10px;
                       padding: 3px 10px; font-size: 12px; font-weight: bold; }
QLabel[role="error"] { color: @DANGER@; font-size: 11px; }
QLabel[role="notice"] { background-color: palette(midlight); color: palette(link); border: 1px solid palette(mid);
                        border-radius: 8px; padding: 8px 12px; font-size: 12px; font-weight: bold; }
QFrame#Card { background-color: palette(base); border: 1px solid palette(shadow); border-radius: 12px; }
QFrame#WrongCard { background-color: @DANGER_SOFT@; border: 1px solid @DANGER_BORDER@; border-radius: 10px; }
QFrame#Divider { background-color: palette(shadow); max-height: 1px; min-height: 1px; border: none; }
QFrame#StatCard { background-color: palette(alternate-base); border: 1px solid palette(shadow); border-radius: 10px; }
QFrame#ScoreCard { background-color: palette(midlight); border: 1px solid palette(shadow); border-radius: 10px; }
QPushButton[compact="true"] { padding: 4px 10px; font-size: 11px; }
QPushButton[segment="true"] { background-color: transparent; border: 1px solid transparent; border-radius: 6px;
                              padding: 4px 8px; color: palette(placeholder-text); font-size: 12px; font-weight: normal; }
QPushButton[segment="true"]:hover { color: palette(link); background-color: palette(midlight); }
QPushButton[segment="true"]:checked { background-color: palette(base); border-color: palette(shadow);
                                      color: palette(link); font-weight: bold; }
QWidget#Segmented { background-color: palette(alternate-base); border-radius: 6px; }
QTabWidget#mainTabs QTabBar::tab { border: 1px solid palette(mid); border-bottom: 2px solid transparent; }
QTabWidget#mainTabs QTabBar::tab:selected { border-color: palette(mid); border-bottom-color: palette(highlight); }
QWidget#OptionsArea QRadioButton, QWidget#OptionsArea QCheckBox {
    border: 1px solid palette(shadow); border-radius: 10px; padding: 11px 14px;
    background-color: palette(base); spacing: 10px; font-size: 13px; color: palette(text); }
QWidget#OptionsArea QRadioButton:hover, QWidget#OptionsArea QCheckBox:hover {
    border-color: palette(dark); background-color: palette(alternate-base); }
QWidget#OptionsArea QRadioButton:checked, QWidget#OptionsArea QCheckBox:checked {
    border-color: palette(highlight); background-color: palette(midlight); color: palette(link); font-weight: bold; }
QWidget#OptionsArea QRadioButton:disabled, QWidget#OptionsArea QCheckBox:disabled {
    background-color: palette(alternate-base); color: palette(window-text); }
QWidget#OptionsArea QRadioButton:disabled:checked, QWidget#OptionsArea QCheckBox:disabled:checked {
    border-color: @SUCCESS@; background-color: @SUCCESS_SOFT@; color: @SUCCESS@; }
QTextEdit#QuestionContent { background: transparent; border: none; font-size: 14px; color: palette(text); }
QTextEdit#ExplanationText { background: transparent; border: none; font-size: 12px; color: palette(placeholder-text); }
QFrame#FeedbackBox { border-radius: 10px; background-color: palette(alternate-base); border: 1px solid palette(shadow); }
QFrame#FeedbackBox[state="correct"] { background-color: @SUCCESS_SOFT@; border: 1px solid @SUCCESS@; }
QFrame#FeedbackBox[state="wrong"] { background-color: @DANGER_SOFT@; border: 1px solid @DANGER_BORDER@; }
QFrame#FeedbackBox[state="info"] { background-color: palette(midlight); border: 1px solid palette(mid); }
QLabel#ResultLabel { background: transparent; font-size: 13px; font-weight: bold; color: palette(window-text); }
QLabel#ResultLabel[state="correct"] { color: @SUCCESS@; }
QLabel#ResultLabel[state="wrong"] { color: @DANGER@; }
QLabel#ResultLabel[state="info"] { color: palette(link); }
QPushButton#CardButton { padding: 0; border-radius: 6px; font-size: 12px; font-weight: normal; }
QPushButton#CardButton[state="idle"] { background-color: palette(alternate-base); border: 1px solid transparent; color: palette(window-text); }
QPushButton#CardButton[state="answered"] { background-color: @WARNING_SOFT@; border: 1px solid @WARNING_BORDER@; color: @WARNING@; }
QPushButton#CardButton[state="correct"] { background-color: @SUCCESS_SOFT@; border: 1px solid @SUCCESS@; color: @SUCCESS@; }
QPushButton#CardButton[state="wrong"] { background-color: @DANGER_SOFT@; border: 1px solid @DANGER_BORDER@; color: @DANGER@; }
QPushButton#CardButton[state="current"] { background-color: palette(highlight); border: 1px solid palette(highlight);
                                          color: palette(highlighted-text); font-weight: bold; }
QLabel#BrandTitle { font-size: 16px; font-weight: bold; color: palette(text); }
QLabel#BrandSub { font-size: 10px; color: palette(placeholder-text); }
QLabel#UserLabel { font-size: 12px; font-weight: bold; color: palette(text); }
QLabel#Avatar { background-color: palette(highlight); color: palette(highlighted-text);
                border-radius: 15px; font-size: 13px; font-weight: bold; }
"""


def extra_qss(scale: float = 1.0) -> str:
    dark = is_dark()
    extra = {
        "@DANGER@": color("danger"),
        "@DANGER_SOFT@": color("danger_soft"),
        "@DANGER_BORDER@": color("danger_border"),
        "@SUCCESS@": color("success"),
        "@SUCCESS_SOFT@": "#eef7f2" if not dark else "#1c2c24",
        "@WARNING@": color("warning"),
        "@WARNING_SOFT@": "#fdf3e2" if not dark else "#33291a",
        "@WARNING_BORDER@": "#ecd3a8" if not dark else "#5a482d",
    }
    qss = _extra_template()
    for key, value in extra.items():
        qss = qss.replace(key, value)

    def repl(match):
        return f"font-size: {max(9, int(int(match.group(1)) * scale + 0.5))}px"

    return _FONT_PX_RE.sub(repl, qss)


def apply_style(widget):
    """将刷题页所需补充选择器限定到页面/对话框自身及其子控件。"""
    if widget is None or not hasattr(widget, 'setStyleSheet'):
        return
    widget.setStyleSheet(extra_qss())


def refresh_icons(root_widget):
    """主题切换后重绘带 icon_name 属性的图标按钮与 BrandMark。"""
    from .icons import line_icon

    if root_widget is None:
        return
    for widget in root_widget.findChildren(QPushButton):
        name = widget.property("icon_name")
        if not name:
            continue
        role = widget.property("icon_role") or "ButtonText"
        size = widget.property("icon_size") or 16
        widget.setIcon(line_icon(name, role, int(size)))
    for widget in root_widget.findChildren(QWidget):
        if isinstance(widget, BrandMark):
            widget.update()


class BrandMark(QWidget):
    """品牌标识（颜色取自宿主主题的 accent / accent_hover）。"""

    def __init__(self, size: int = 34, glyph: str = "题", parent=None):
        super().__init__(parent)
        self._sz = size
        self._glyph = glyph
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        inset = max(1.0, self._sz * 0.04)
        rect = QRectF(inset, inset, self._sz - 2 * inset, self._sz - 2 * inset)
        grad = QLinearGradient(0, 0, self._sz, self._sz)
        grad.setColorAt(0.0, QColor(color("accent")))
        grad.setColorAt(1.0, QColor(color("accent_hover")))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(grad))
        radius = self._sz * 0.27
        p.drawRoundedRect(rect, radius, radius)
        font = QFont("Microsoft YaHei UI")
        font.setBold(True)
        font.setPixelSize(max(10, int(self._sz * 0.5)))
        p.setFont(font)
        p.setPen(QColor(color("on_accent")))
        p.drawText(rect, Qt.AlignmentFlag.AlignCenter, self._glyph)
        p.end()
