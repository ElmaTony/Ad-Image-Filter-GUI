# -*- coding: utf-8 -*-
"""Apple 液态玻璃基础交互组件：空状态、真实模糊折射 Toast 与快捷命令面板。"""
import time

from PySide6.QtCore import Qt, QEvent, QPointF, QPropertyAnimation, QRect, QRectF, QSize, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import (
    QApplication, QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPushButton, QSizePolicy, QStyle, QStyledItemDelegate,
    QVBoxLayout, QWidget,
)

import cds_tokens as T
from cds_tokens import T as TT
import glass_engine as GE


def _parent_is_dark(parent) -> bool:
    theme = getattr(parent, "theme", None) if parent is not None else None
    if theme in ("dark", "light"):
        return theme == "dark"
    try:
        from qfluentwidgets import isDarkTheme
        return bool(isDarkTheme())
    except Exception:
        return False


def _font(px=13, bold=False):
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(px)
    if bold:
        f.setBold(True)
    return f


class _AutoSyncLabel(QLabel):
    """文案变更时自动触发父空状态卡片重算高度，防止多行换行被裁切。"""

    def __init__(self, text="", parent=None, on_change=None):
        super().__init__(text, parent)
        self._on_change = on_change

    def setText(self, text):
        super().setText(text)
        if callable(self._on_change):
            self._on_change()


# ============================================================ 空状态（居中卡片，自适应文案高度）
class CDSEmptyState(QWidget):
    def __init__(self, glyph="", title="", desc="", parent=None):
        super().__init__(parent)
        self.dark = _parent_is_dark(parent)
        self.setAttribute(Qt.WA_StyledBackground, False)
        self._card = QWidget(self)
        self._card.setAttribute(Qt.WA_StyledBackground, False)
        lay = QVBoxLayout(self._card)
        lay.setContentsMargins(32, 24, 32, 24)
        lay.setSpacing(8)
        self.title = _AutoSyncLabel(title, self._card, on_change=self.sync_layout)
        self.title.setAlignment(Qt.AlignCenter)
        self.title.setFont(_font(15, bold=True))
        self.title.setWordWrap(True)
        self.title.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        lay.addWidget(self.title)
        self.desc = _AutoSyncLabel(desc, self._card, on_change=self.sync_layout)
        self.desc.setAlignment(Qt.AlignCenter)
        self.desc.setFont(_font(12))
        self.desc.setWordWrap(True)
        self.desc.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        lay.addWidget(self.desc)
        self.refresh_theme(self.dark)
        self.sync_layout()

    def sizeHint(self):
        return QSize(360, 140)

    def minimumSizeHint(self):
        return QSize(140, 88)

    def sync_layout(self):
        w, h = self.width(), self.height()
        pad_x = 16 if (0 < w < 280) else 32
        pad_y = 14 if (0 < h < 140) else 24
        gap = 6 if (0 < h < 140) else 8
        if self._card.layout() is not None:
            self._card.layout().setContentsMargins(pad_x, pad_y, pad_x, pad_y)
            self._card.layout().setSpacing(gap)
        max_card_w = min(444, max(120, w - 24)) if w > 0 else 444
        content_w = max(88, min(380, max_card_w - pad_x * 2))
        fm_t = self.title.fontMetrics()
        fm_d = self.desc.fontMetrics()
        ideal_t = max((fm_t.horizontalAdvance(line) for line in self.title.text().splitlines()), default=0)
        ideal_d = max((fm_d.horizontalAdvance(line) for line in self.desc.text().splitlines()), default=0)
        ideal_w = max(min(176, content_w), min(content_w, max(ideal_t, ideal_d) + 12))
        base_t = self.title.heightForWidth(content_w) if self.title.hasHeightForWidth() else self.title.sizeHint().height()
        base_d = self.desc.heightForWidth(content_w) if self.desc.hasHeightForWidth() else self.desc.sizeHint().height()
        if ideal_w < content_w:
            t_i = self.title.heightForWidth(ideal_w) if self.title.hasHeightForWidth() else base_t
            d_i = self.desc.heightForWidth(ideal_w) if self.desc.hasHeightForWidth() else base_d
            if t_i <= base_t and d_i <= base_d:
                content_w = ideal_w
        card_w = min(max_card_w, content_w + pad_x * 2)
        real_content_w = max(88, card_w - pad_x * 2)
        t_hfw = self.title.heightForWidth(real_content_w) if self.title.hasHeightForWidth() else self.title.sizeHint().height()
        d_hfw = self.desc.heightForWidth(real_content_w) if self.desc.hasHeightForWidth() else self.desc.sizeHint().height()
        title_h = max(20, t_hfw) + 4
        desc_h = max(18, d_hfw) + 4
        card_h = title_h + desc_h + gap + pad_y * 2
        if h > 0:
            card_h = min(max(64, h - 16), card_h)
        max_inner_h = max(36, card_h - pad_y * 2 - gap)
        if title_h + desc_h > max_inner_h:
            # 矮容器下按比例同时收缩 title_h 与 desc_h，避免固定高度超限导致两行互相压叠
            title_h = min(title_h, max(20, int(max_inner_h * 0.52)))
            desc_h = max(16, max_inner_h - title_h)
        self.title.setFixedHeight(title_h)
        self.desc.setFixedHeight(desc_h)
        cx = max(0, (w - card_w) // 2)
        cy = max(0, (h - card_h) // 2)
        self._card.setGeometry(cx, cy, card_w, card_h)
        if self._card.layout() is not None:
            self._card.layout().activate()
        self.update()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.sync_layout()

    def showEvent(self, event):
        super().showEvent(event)
        self.sync_layout()

    def refresh_theme(self, dark: bool):
        self.dark = dark
        self.title.setStyleSheet(f"color: {T.c(dark, TT.text)}; background: transparent;")
        self.desc.setStyleSheet(f"color: {T.c(dark, TT.text_2)}; background: transparent;")
        self.update()

    def paintEvent(self, _event):
        if self.width() < 120 or self.height() < 90:
            return
        cr = self._card.geometry()
        if cr.isEmpty():
            return
        card_rect = QRectF(cr)
        p = QPainter(self)
        GE.paint_glass_surface(
            p, card_rect, self.dark,
            radius=T.R_XL,
            fill_color=T.c(self.dark, TT.glass_card),
            top_specular=True,
            elevated=True,
            accent_rgb=T.accent_rgb(self.dark),
        )


# ============================================================ Toast（右下角液态玻璃自消失）
class CDSToast(QFrame):
    _stack = []

    def __init__(self, parent, text, kind="ok"):
        super().__init__(parent)
        self.setAttribute(Qt.WA_StyledBackground, False)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.kind = kind
        self.dark = _parent_is_dark(parent)
        self._closing = False
        self._raw_text = text
        self._backdrop_pix = None
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 0, 14, 0)
        lay.setSpacing(8)
        icon = {"ok": "✓", "warn": "!", "err": "✕"}.get(kind, "✓")
        self.ico = QLabel(icon, self)
        self.ico.setFont(_font(12, bold=True))
        self.ico.setFixedSize(20, 20)
        self.ico.setAlignment(Qt.AlignCenter)
        self.lbl = QLabel(text, self)
        self.lbl.setFont(_font(12))
        lay.addWidget(self.ico)
        lay.addWidget(self.lbl)
        self.setFixedHeight(38)
        self.adjustSize()
        self.refresh_theme(self.dark, capture_backdrop=False)
        self._effect = QGraphicsOpacityEffect(self)
        self._effect.setOpacity(0.0)
        self.setGraphicsEffect(self._effect)
        self._anim = QPropertyAnimation(self._effect, b"opacity", self)
        self._anim.setDuration(T.DUR_BASE)
        self._anim.setEasingCurve(T.EASE_OUT)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.finished.connect(self._on_fade_in_done)
        self._pos_anim = None
        self._dismiss_timer = QTimer(self)
        self._dismiss_timer.setSingleShot(True)
        self._dismiss_timer.timeout.connect(self._fade_out)
        self._backdrop_timer = QTimer(self)
        self._backdrop_timer.setSingleShot(True)
        self._backdrop_timer.setInterval(50)
        self._backdrop_timer.timeout.connect(self._refresh_backdrop_deferred)
        self.destroyed.connect(self._on_destroyed)

    def _on_fade_in_done(self):
        # 淡入完成后卸载 QGraphicsOpacityEffect，消除高 DPI 下离屏缓存导致的字体微虚与性能损耗
        if not self._closing:
            try:
                self.setGraphicsEffect(None)
                self._effect = None
            except RuntimeError:
                pass

    def _schedule_backdrop(self):
        if not self._closing:
            self._backdrop_timer.start()

    def _refresh_backdrop_deferred(self):
        if not self._closing:
            self._capture_backdrop()
            self.update()

    def _apply_backdrop_image(self, img):
        if img is not None and not img.isNull():
            # Toast 高仅 38px，关闭边缘折射免除 6 张网格构建与 3 次 remap，弹出主线程耗时压至 ~2ms
            self._backdrop_pix = GE.blur_and_refract(
                img,
                radius=16.0,
                saturate=1.18,
                refract_px=0.0,
                tint=T.c(self.dark, TT.glass_backdrop_tint),
                corner_radius=10.0,
            )
        else:
            self._backdrop_pix = None

    def _capture_backdrop(self):
        host = self.parent()
        if host is None or not isinstance(host, QWidget):
            self._backdrop_pix = None
            return
        try:
            if not host.isVisible() or self.width() <= 4 or self.height() <= 4:
                self._backdrop_pix = None
                return
            img = GE.capture_backdrop(host, self.geometry(), hide_widgets=tuple(CDSToast._stack))
            self._apply_backdrop_image(img)
        except RuntimeError:
            self._backdrop_pix = None

    def paintEvent(self, _event):
        p = QPainter(self)
        GE.paint_glass_surface(
            p, self.rect(), self.dark,
            radius=10.0,
            fill_color=T.c(self.dark, TT.glass_elevated),
            top_specular=True,
            elevated=False,
            backdrop_pix=self._backdrop_pix,
            border_color=T.c(self.dark, TT.border_strong if self.dark else TT.border),
            inset=0.5,
        )
        # 图标左侧语义发光柔光圆点底衬（与 20×20 居中符号严格同心）
        col = {"ok": T.c(self.dark, TT.ok), "warn": T.c(self.dark, TT.warn), "err": T.c(self.dark, TT.danger)}.get(
            self.kind, T.c(self.dark, TT.ok))
        ig = self.ico.geometry()
        if not ig.isEmpty():
            glow = GE.parse_color(col)
            glow.setAlpha(46 if self.dark else 34)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(glow)
            p.drawEllipse(QRectF(ig))

    def refresh_theme(self, dark: bool, *, capture_backdrop: bool = True):
        self.dark = bool(dark)
        color = {"ok": T.c(dark, TT.ok), "warn": T.c(dark, TT.warn), "err": T.c(dark, TT.danger)}.get(
            self.kind, T.c(dark, TT.ok))
        self.setStyleSheet("CDSToast { background: transparent; border: none; }")
        self.ico.setStyleSheet(f"color: {color}; background: transparent;")
        self.lbl.setStyleSheet(f"color: {T.c(dark, TT.text)}; background: transparent;")
        if capture_backdrop:
            self._capture_backdrop()
        self.update()

    @classmethod
    def _layout_stack(cls, host, *, refresh_backdrop_now: bool = False):
        alive = []
        cleaned = []
        for toast in cls._stack:
            try:
                p = toast.parent()
            except RuntimeError:
                continue
            cleaned.append(toast)
            if p is host and not toast._closing:
                alive.append(toast)
        cls._stack = cleaned
        try:
            hw, hh = host.width(), host.height()
        except RuntimeError:
            return
        bottom_safe = T.TOAST_MARGIN
        for bar_name in ("bot", "footer", "decision_bar", "log"):
            bar = getattr(host, bar_name, None)
            if bar is not None:
                try:
                    if bar.isVisible() and bar.height() > 0:
                        bottom_safe += bar.height()
                except RuntimeError:
                    continue
        top_min = T.TOAST_MARGIN + 48
        # 低窗口防顶部重叠：根据可用垂直空间动态限定最大同时堆叠条数，超出的最老项提前淡出
        avail_h = max(46, hh - bottom_safe - top_min)
        max_slots = max(1, min(4, avail_h // 46))
        while len(alive) > max_slots:
            oldest = alive.pop(0)
            oldest._dismiss_timer.stop()
            oldest._fade_out()
        moved = []
        # 统计正在淡出的同宿主 Toast 已占据的 y 槽位，避免新/下移 Toast 与淡出项在同一坐标重叠重影
        closing_ys = []
        for t_item in cls._stack:
            try:
                if t_item.parent() is host and t_item._closing and t_item.isVisible():
                    closing_ys.append(t_item.y())
            except RuntimeError:
                continue
        step_h = 46
        next_y = hh - bottom_safe
        for toast in alive:
            max_w = max(120, hw - T.TOAST_MARGIN * 2)
            toast.setMaximumWidth(max_w)
            raw = getattr(toast, "_raw_text", toast.lbl.text())
            text_budget = max(60, max_w - 64)
            elided = toast.lbl.fontMetrics().elidedText(raw, Qt.ElideRight, text_budget)
            if toast.lbl.text() != elided:
                toast.lbl.setText(elided)
            toast.adjustSize()
            x = max(T.TOAST_MARGIN, hw - T.TOAST_MARGIN - toast.width())
            y = next_y - toast.height()
            while any(abs(y - cy) < toast.height() - 4 for cy in closing_ys) and y - step_h >= top_min:
                y -= step_h
            y = max(top_min, y)
            next_y = y - 8
            toast.move(x, y)
            moved.append(toast)
        if refresh_backdrop_now and moved:
            # 共享一次联合区域截屏并切片给堆叠中所有 Toast，避免 N 条 Toast 重复 N 次整窗 render
            try:
                if host.isVisible():
                    union = moved[0].geometry()
                    for t_item in moved[1:]:
                        union = union.united(t_item.geometry())
                    full_img = GE.capture_backdrop(host, union, hide_widgets=tuple(cls._stack))
                    if not full_img.isNull():
                        dpr = max(1.0, float(full_img.devicePixelRatio()))
                        for t_item in moved:
                            g = t_item.geometry()
                            sub = full_img.copy(
                                int(round((g.left() - union.left()) * dpr)),
                                int(round((g.top() - union.top()) * dpr)),
                                max(1, int(round(g.width() * dpr))),
                                max(1, int(round(g.height() * dpr))),
                            )
                            sub.setDevicePixelRatio(dpr)
                            t_item._apply_backdrop_image(sub)
                            t_item.update()
                        return
            except RuntimeError:
                pass
        for toast in moved:
            if toast.isVisible():
                toast._schedule_backdrop()

    @classmethod
    def close_for_host(cls, host):
        remain = []
        for toast in list(cls._stack):
            try:
                if toast.parent() is host:
                    toast._dismiss_timer.stop()
                    toast._backdrop_timer.stop()
                    toast._anim.stop()
                    out_anim = getattr(toast, "_out_anim", None)
                    if out_anim is not None:
                        out_anim.stop()
                    toast.close()
                    toast.deleteLater()
                else:
                    remain.append(toast)
            except RuntimeError:
                continue
        cls._stack = remain

    @classmethod
    def show(cls, parent, text, kind="ok"):
        active_for_host = []
        for item in list(cls._stack):
            try:
                if item.parent() is parent and not item._closing:
                    active_for_host.append(item)
            except RuntimeError:
                continue
        while len(active_for_host) >= 4:
            oldest = active_for_host.pop(0)
            oldest._dismiss_timer.stop()
            oldest._fade_out()
        t = cls(parent, text, kind)
        cls._stack.append(t)
        cls._layout_stack(parent, refresh_backdrop_now=True)
        QFrame.show(t)
        t.raise_()
        # 完成背景截取与上屏后再启动淡入动画，消除首帧跳现
        t._anim.start()
        t._dismiss_timer.start(T.TOAST_MS)
        return t

    def _fade_out(self):
        if self._closing:
            return
        self._closing = True
        self._backdrop_timer.stop()
        self._anim.stop()
        cur_op = 1.0
        if self._effect is None:
            self._effect = QGraphicsOpacityEffect(self)
            self._effect.setOpacity(1.0)
            self.setGraphicsEffect(self._effect)
        else:
            cur_op = float(self._effect.opacity())
        self._out_anim = QPropertyAnimation(self._effect, b"opacity", self)
        self._out_anim.setDuration(T.DUR_BASE)
        self._out_anim.setEasingCurve(T.EASE_OUT)
        self._out_anim.setStartValue(cur_op)
        self._out_anim.setEndValue(0.0)
        self._out_anim.finished.connect(self._done)
        self._out_anim.start()

    def _on_destroyed(self, *_args):
        CDSToast._stack = [item for item in CDSToast._stack if item is not self]

    def _done(self):
        host = self.parent()
        if self in CDSToast._stack:
            CDSToast._stack.remove(self)
        self.close()
        self.deleteLater()
        if host is not None:
            CDSToast._layout_stack(host)


# ============================================================ 命令面板行绘制委托（支持快捷键徽章）
class _PaletteItemDelegate(QStyledItemDelegate):
    def __init__(self, palette_widget):
        super().__init__(palette_widget)
        self._pal = palette_widget
        self._f_main = _font(13)
        self._f_main_sel = _font(13, bold=True)
        self._f_key = _font(11)

    def sizeHint(self, option, index):
        fm = QFontMetrics(self._f_main)
        return QSize(option.rect.width(), max(34, fm.height() + 14))

    def paint(self, painter, option, index):
        dark = self._pal.dark
        rect = option.rect.adjusted(2, 1, -2, -1)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        enabled = bool(index.data(Qt.UserRole + 1) is not False)
        text = str(index.data(Qt.DisplayRole) or "")
        shortcut = str(index.data(Qt.UserRole + 2) or "")

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)

        accent_hex = T.c(dark, TT.clay)
        if selected and enabled:
            painter.setPen(QPen(GE.parse_color(T.c(dark, TT.border_clay)), 1.0))
            painter.setBrush(GE.parse_color(T.c(dark, TT.clay_fill)))
            painter.drawRoundedRect(QRectF(rect), 8.0, 8.0)
        elif hovered and enabled:
            painter.setPen(Qt.NoPen)
            painter.setBrush(GE.parse_color(T.c(dark, TT.hover)))
            painter.drawRoundedRect(QRectF(rect), 8.0, 8.0)

        right_pad = 12
        if shortcut:
            painter.setFont(self._f_key)
            fm_k = painter.fontMetrics()
            kw = fm_k.horizontalAdvance(shortcut) + 12
            kr = QRectF(rect.right() - kw - 8, rect.center().y() - 9.5, kw, 19.0)
            painter.setPen(QPen(GE.parse_color(T.c(dark, TT.border)), 1.0))
            painter.setBrush(GE.parse_color(T.c(dark, TT.seg_track)))
            painter.drawRoundedRect(kr, 5.0, 5.0)
            painter.setPen(GE.parse_color(T.c(dark, TT.text_2 if enabled else TT.text_3)))
            painter.drawText(kr, Qt.AlignCenter, shortcut)
            right_pad = int(kw + 20)

        painter.setFont(self._f_main_sel if (selected and enabled) else self._f_main)
        if not enabled:
            fg = GE.parse_color(T.c(dark, TT.text_3))
        elif selected:
            fg = GE.parse_color(accent_hex)
        else:
            fg = GE.parse_color(T.c(dark, TT.text))
        painter.setPen(fg)
        text_rect = rect.adjusted(12, 0, -right_pad, 0)
        elided = painter.fontMetrics().elidedText(text, Qt.ElideRight, max(20, text_rect.width()))
        painter.drawText(text_rect, Qt.AlignLeft | Qt.AlignVCenter, elided)
        painter.restore()


# ============================================================ 命令面板（Ctrl+K，真实玻璃模糊折射）
class CDSCommandPalette(QWidget):
    """浮层：输入框 + 结果列表；↑↓ 选择，Enter/单击 执行，Esc 或点击外部关闭。"""

    def __init__(self, parent, commands):
        super().__init__(parent)
        self.cmds = commands  # [(显示名, 回调), (显示名, 回调, 可用), (显示名, 回调, 可用, 快捷键)]
        self.dark = _parent_is_dark(parent)
        self._backdrop_pix = None
        self._cursor_pos: QPointF | None = None
        self._prev_focus = QApplication.focusWidget()
        self._running_command = False
        self._restored_focus = False
        self._last_glow_ts = 0.0
        self._backdrop_debounce = QTimer(self)
        self._backdrop_debounce.setSingleShot(True)
        self._backdrop_debounce.setInterval(80)
        self._backdrop_debounce.timeout.connect(self._refresh_backdrop_debounced)
        self.setAttribute(Qt.WA_StyledBackground, False)
        self.setMouseTracking(True)
        self.setWindowFlags(Qt.Widget)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 19, 20, 16)
        lay.setSpacing(10)
        header = QHBoxLayout()
        self._title_lbl = QLabel('快捷命令', self)
        self._title_lbl.setFont(_font(14, True))
        self._title_lbl.setMouseTracking(True)
        header.addWidget(self._title_lbl)
        header.addStretch()
        self._close_btn = QPushButton('×', self)
        self._close_btn.setAccessibleName('关闭命令面板')
        self._close_btn.setToolTip('关闭命令面板 (Esc)')
        self._close_btn.setCursor(Qt.PointingHandCursor)
        self._close_btn.setFixedSize(28, 28)
        self._close_btn.setMouseTracking(True)
        self._close_btn.clicked.connect(self.close)
        header.addWidget(self._close_btn)
        lay.addLayout(header)
        self.edit = QLineEdit(self)
        self.edit.setPlaceholderText("搜索命令…（支持空格分词，Esc 关闭）")
        self.edit.setFixedHeight(34)
        self.edit.setMouseTracking(True)
        self.edit.textChanged.connect(self._filter)
        self.edit.returnPressed.connect(self._run_current)
        self.edit.installEventFilter(self)
        lay.addWidget(self.edit)
        self.list = QListWidget(self)
        self.list.setFrameShape(QListWidget.NoFrame)
        self.list.setMouseTracking(True)
        self.list.viewport().setMouseTracking(True)
        self.list.viewport().installEventFilter(self)
        self.list.setItemDelegate(_PaletteItemDelegate(self))
        self.list.itemClicked.connect(self._run_current)
        self.list.itemActivated.connect(self._run_current)
        self.list.installEventFilter(self)
        lay.addWidget(self.list)
        hint = QLabel('↑ ↓ 选择    Enter 或单击执行    Esc 关闭', self)
        hint.setObjectName('commandHint')
        hint.setMouseTracking(True)
        self._hint_lbl = hint
        lay.addWidget(hint)
        self._escape = QShortcut(QKeySequence('Esc'), self)
        self._escape.setContext(Qt.WidgetWithChildrenShortcut)
        self._escape.activated.connect(self.close)
        self._host = parent
        self._app_filter_installed = False
        qapp = QApplication.instance()
        if qapp is not None:
            qapp.installEventFilter(self)
            self._app_filter_installed = True
        self.destroyed.connect(self._remove_app_filter)
        self._filter("")
        self.refresh_theme(self.dark, capture_backdrop=False)
        self.reposition(parent)
        self.edit.setFocus()

    def _refresh_backdrop_debounced(self):
        if self.isVisible():
            self._capture_backdrop()
            self.update()

    def _capture_backdrop(self):
        host = getattr(self, "_host", None)
        if host is None:
            self._backdrop_pix = None
            return
        try:
            if not host.isVisible() or self.width() <= 16 or self.height() <= 16:
                self._backdrop_pix = None
                return
            img = GE.capture_backdrop(host, self.geometry().adjusted(4, 4, -4, -4), hide_widgets=(self,))
            if not img.isNull():
                self._backdrop_pix = GE.blur_and_refract(
                    img,
                    radius=28.0,
                    saturate=1.42,
                    refract_px=6.5,
                    tint=T.c(self.dark, TT.glass_backdrop_tint),
                    corner_radius=float(T.R_XL),
                )
            else:
                self._backdrop_pix = None
        except RuntimeError:
            self._backdrop_pix = None

    def leaveEvent(self, event):
        if self._cursor_pos is not None:
            self._cursor_pos = None
            self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rf = QRectF(self.rect()).adjusted(4.0, 4.0, -4.0, -4.0)
        # 严格控制在 4px 内缩安全区内绘制两层柔和微影（spread+dy <= 3.8px），零硬边裁切
        p.setPen(Qt.NoPen)
        for spread, dy, alpha in ((2.4, 1.4, 18 if self.dark else 13), (1.3, 0.8, 22 if self.dark else 10)):
            p.setBrush(QColor(0, 0, 0, alpha))
            sr = rf.adjusted(-spread, -spread + dy, spread, spread + dy)
            p.drawRoundedRect(sr, float(T.R_XL) + spread * 0.5, float(T.R_XL) + spread * 0.5)
        GE.paint_glass_surface(
            p, rf, self.dark,
            radius=float(T.R_XL),
            fill_color=T.c(self.dark, TT.glass_elevated),
            top_specular=True,
            elevated=False,
            cursor_pos=self._cursor_pos,
            accent_rgb=T.accent_rgb(self.dark),
            backdrop_pix=self._backdrop_pix,
            inset=0.0,
        )
        # 基于提示标签实际位置绘制底部提示区微细分隔线，不随字号/DPI 漂移
        if self.height() > 100 and hasattr(self, "_hint_lbl"):
            sep = GE.parse_color(T.c(self.dark, TT.border_soft))
            p.setPen(QPen(sep, 1.0))
            y_sep = self._hint_lbl.geometry().top() - 5
            if y_sep > 40:
                p.drawLine(22, y_sep, self.width() - 22, y_sep)

    def _remove_app_filter(self, *_args):
        if getattr(self, "_app_filter_installed", False):
            qapp = QApplication.instance()
            if qapp is not None:
                try:
                    qapp.removeEventFilter(self)
                except RuntimeError:
                    pass
            self._app_filter_installed = False

    def _restore_host_focus(self):
        if self._restored_focus or self._running_command:
            return
        self._restored_focus = True
        host = getattr(self, "_host", None)
        if QApplication.activeModalWidget() is not None:
            return
        prev = self._prev_focus
        if prev is not None and prev is not self and not self.isAncestorOf(prev):
            try:
                if prev.isVisible() and prev.isEnabled():
                    prev.setFocus(Qt.OtherFocusReason)
                    return
            except RuntimeError:
                pass
        if host is not None:
            grid = getattr(host, "grid", None)
            if grid is not None:
                try:
                    if grid.isVisible():
                        grid.setFocus(Qt.OtherFocusReason)
                except RuntimeError:
                    pass

    def showEvent(self, event):
        super().showEvent(event)
        if not getattr(self, "_app_filter_installed", False):
            qapp = QApplication.instance()
            if qapp is not None:
                qapp.installEventFilter(self)
                self._app_filter_installed = True
        self._capture_backdrop()

    def hideEvent(self, event):
        self._remove_app_filter()
        super().hideEvent(event)

    def closeEvent(self, event):
        self._backdrop_debounce.stop()
        self._remove_app_filter()
        self._restore_host_focus()
        self._backdrop_pix = None
        self._prev_focus = None
        self.cmds = []
        self._host = None
        super().closeEvent(event)
        # 在调用方同步检查完 isVisible() 后再在下一轮事件循环销毁旧弹窗，防僵尸堆叠且兼容已有断言
        QTimer.singleShot(200, self._cleanup_after_close)

    def _cleanup_after_close(self):
        try:
            if not self.isVisible():
                self.deleteLater()
        except RuntimeError:
            pass

    def reposition(self, parent):
        if parent is None:
            self.resize(568, 448)
            return
        w = max(288, min(568, parent.width() - 24))
        top_margin = min(92, max(40, (parent.height() - 260) // 4))
        h = max(228, min(448, parent.height() - top_margin - 16))
        self.resize(w, h)
        x = max(12, (parent.width() - w) // 2)
        y = max(40, min(top_margin, parent.height() - h - 12))
        self.move(x, y)
        if self.isVisible():
            # 窗口缩放期间保留旧模糊底图避免白板闪烁，防抖结束后无缝刷新
            self._backdrop_debounce.start()

    def refresh_theme(self, dark: bool, *, capture_backdrop: bool = True):
        self.dark = dark
        accent = T.c(dark, TT.clay)
        bdr = T.c(dark, TT.border)
        sb = T.c(dark, TT.scrollbar)
        sb_h = T.c(dark, TT.scrollbar_hover)
        self.setStyleSheet(
            f"CDSCommandPalette {{ background: transparent; border: none; }}"
            f"QLabel {{ color:{T.c(dark, TT.text)}; background:transparent; }}"
            f"QLabel#commandHint {{ color:{T.c(dark, TT.text_2)}; font-size:11px; }}"
            f"QPushButton {{ color:{T.c(dark, TT.text_2)}; background:transparent; border:1px solid transparent; border-radius:8px; font-size:16px; outline:none; }}"
            f"QPushButton:hover {{ background:{T.c(dark, TT.clay_fill)}; color:{accent}; }}"
            f"QPushButton:focus {{ border:1px solid {accent}; color:{accent}; }}")
        self.edit.setStyleSheet(
            f"QLineEdit {{ background: {T.c(dark, TT.seg_track)};"
            f" border: 1px solid {bdr};"
            f" border-radius: {T.R_LG}px; padding: 0 12px; color: {T.c(dark, TT.text)}; }}"
            f"QLineEdit:focus {{ border: 1px solid {accent}; background: {T.c(dark, TT.glass_card)}; }}")
        self.list.setStyleSheet(
            f"QListWidget {{ background: transparent; color: {T.c(dark, TT.text)}; outline: none; }}"
            f"QListWidget::item {{ padding: 0; border: none; }}"
            f"QScrollBar:vertical {{ background: transparent; width: 6px; margin: 2px 1px; }}"
            f"QScrollBar::handle:vertical {{ background: {sb}; border-radius: 3px; min-height: 28px; }}"
            f"QScrollBar::handle:vertical:hover {{ background: {sb_h}; }}"
            f"QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,"
            f"QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: none; height: 0px; }}")
        if capture_backdrop and self.isVisible():
            self._capture_backdrop()
        self.list.viewport().update()
        self.update()

    def _filter(self, q):
        self.list.clear()
        ql = q.strip().lower()
        tokens = [tok for tok in ql.split() if tok]
        first_enabled = -1
        for entry in self.cmds:
            name, fn = entry[0], entry[1]
            enabled = bool(entry[2]) if len(entry) > 2 else True
            shortcut = str(entry[3]) if len(entry) > 3 and entry[3] else ""
            if tokens:
                hay = f"{name} {shortcut}".lower()
                if not all(tok in hay for tok in tokens):
                    continue
            it = QListWidgetItem(name if enabled else f"{name}（当前不可用）")
            it.setData(Qt.UserRole, fn)
            it.setData(Qt.UserRole + 1, enabled)
            it.setData(Qt.UserRole + 2, shortcut)
            if not enabled:
                it.setFlags(it.flags() & ~Qt.ItemIsEnabled)
            elif first_enabled < 0:
                first_enabled = self.list.count()
            self.list.addItem(it)
        if self.list.count() == 0:
            empty_it = QListWidgetItem("未找到匹配命令")
            empty_it.setData(Qt.UserRole + 1, False)
            empty_it.setFlags(Qt.NoItemFlags)
            self.list.addItem(empty_it)
        if first_enabled >= 0:
            self.list.setCurrentRow(first_enabled)
        else:
            self.list.setCurrentRow(-1)

    def _move_selection(self, delta: int):
        count = self.list.count()
        if count <= 0:
            return

        def _enabled(row: int) -> bool:
            it = self.list.item(row)
            return bool(it is not None and it.data(Qt.UserRole + 1) is not False and (it.flags() & Qt.ItemIsEnabled))

        cur = self.list.currentRow()
        step = -1 if delta < 0 else 1
        start = (0 if step > 0 else count - 1) if cur < 0 else (cur + step) % count
        for offset in range(count):
            nxt = (start + offset * step) % count
            if _enabled(nxt):
                self.list.setCurrentRow(nxt)
                self.list.scrollToItem(self.list.item(nxt))
                return
        self.list.setCurrentRow(-1)

    def _select_edge(self, first: bool):
        count = self.list.count()
        order = range(count) if first else range(count - 1, -1, -1)
        for row in order:
            it = self.list.item(row)
            if it is not None and it.data(Qt.UserRole + 1) is not False and (it.flags() & Qt.ItemIsEnabled):
                self.list.setCurrentRow(row)
                self.list.scrollToItem(it)
                return

    def _run_current(self, item=None):
        if not self.isVisible():
            return
        it = item if item is not None else self.list.currentItem()
        if it is None or it.data(Qt.UserRole + 1) is False or not (it.flags() & Qt.ItemIsEnabled):
            return
        fn = it.data(Qt.UserRole)
        self._running_command = True
        host = getattr(self, "_host", None)
        prev = self._prev_focus
        self.close()
        fw_before = QApplication.focusWidget()
        if callable(fn):
            fn()
        # 命令未弹出模态窗口且未主动把焦点切到新控件时，恢复原焦点或交还给主网格（防止被搜索框劫持）
        if QApplication.activeModalWidget() is None and host is not None:
            fw = QApplication.focusWidget()
            f_search = getattr(host, "f_search", None)
            hijacked_by_search = (fw is f_search and prev is not f_search)
            if fw is None or fw is host or fw is fw_before or hijacked_by_search:
                restored = False
                if prev is not None and prev is not self and not self.isAncestorOf(prev):
                    try:
                        if prev.isVisible() and prev.isEnabled():
                            prev.setFocus(Qt.OtherFocusReason)
                            restored = True
                    except RuntimeError:
                        pass
                if not restored:
                    grid = getattr(host, "grid", None)
                    if grid is not None:
                        try:
                            if grid.isVisible():
                                grid.setFocus(Qt.OtherFocusReason)
                        except RuntimeError:
                            pass

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.close()
        elif e.key() in (Qt.Key_Up, Qt.Key_Down):
            self._move_selection(-1 if e.key() == Qt.Key_Up else 1)
        elif e.key() in (Qt.Key_Home, Qt.Key_End):
            self._select_edge(e.key() == Qt.Key_Home)
        else:
            super().keyPressEvent(e)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.MouseMove and self.isVisible() and isinstance(watched, QWidget):
            try:
                if watched is self or self.isAncestorOf(watched):
                    now = time.monotonic()
                    if now - self._last_glow_ts >= 0.030:
                        pt = QPointF(watched.mapTo(self, event.position().toPoint()))
                        if self._cursor_pos is None or abs(self._cursor_pos.x() - pt.x()) >= 2.0 or abs(self._cursor_pos.y() - pt.y()) >= 2.0:
                            self._last_glow_ts = now
                            self._cursor_pos = pt
                            self.update()
            except RuntimeError:
                pass
            return False
        if event.type() == QEvent.WindowDeactivate and self.isVisible():
            host = getattr(self, "_host", None)
            if watched is self.window() or (host is not None and watched is host):
                self.close()
                return False
        if event.type() == QEvent.Wheel and self.isVisible() and isinstance(watched, QWidget):
            if watched is not self and not self.isAncestorOf(watched) and watched.window() is self.window():
                return True  # 面板打开期间拦截底层滚动，避免静态玻璃底图与背景脱节
        if watched not in (self.edit, self.list, self.list.viewport()) and event.type() == QEvent.MouseButtonPress and self.isVisible():
            if isinstance(watched, QWidget):
                if watched is self or self.isAncestorOf(watched):
                    return False
                host = getattr(self, "_host", None)
                btn_palette = getattr(host, "btn_palette", None) if host is not None else None
                if btn_palette is not None and (watched is btn_palette or btn_palette.isAncestorOf(watched)):
                    return False
                if watched.window() is self.window():
                    self.close()
                    return True  # 吞掉本次外部点击，防止穿透误触底下按钮或卡片勾选
            return False
        if watched is self.edit and event.type() == QEvent.ShortcutOverride and event.matches(QKeySequence.Undo):
            event.accept()
            return True
        if watched is self.edit and event.type() == QEvent.KeyPress:
            if event.key() == Qt.Key_Escape:
                self.close()
                return True
            if event.key() in (Qt.Key_Up, Qt.Key_Down):
                self._move_selection(-1 if event.key() == Qt.Key_Up else 1)
                return True
            if event.key() in (Qt.Key_Home, Qt.Key_End) and not self.edit.text():
                self._select_edge(event.key() == Qt.Key_Home)
                return True
        if watched is self.list and event.type() == QEvent.InputMethod:
            self.edit.setFocus(Qt.OtherFocusReason)
            QApplication.sendEvent(self.edit, event)
            return True
        if watched is self.list and event.type() == QEvent.KeyPress:
            if event.key() == Qt.Key_Escape:
                self.close()
                return True
            if event.key() in (Qt.Key_Up, Qt.Key_Down):
                self._move_selection(-1 if event.key() == Qt.Key_Up else 1)
                return True
            if event.key() in (Qt.Key_Home, Qt.Key_End):
                self._select_edge(event.key() == Qt.Key_Home)
                return True
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                self._run_current()
                return True
            txt = event.text()
            if (event.key() == Qt.Key_Backspace or (txt and txt.isprintable())) and not (
                    event.modifiers() & (Qt.ControlModifier | Qt.AltModifier)):
                self.edit.setFocus(Qt.OtherFocusReason)
                QApplication.sendEvent(self.edit, event)
                return True
        return super().eventFilter(watched, event)

    @classmethod
    def popup(cls, parent, commands):
        p = cls(parent, commands)
        p.show()
        p.raise_()
        p.edit.setFocus(Qt.ShortcutFocusReason)
        return p
