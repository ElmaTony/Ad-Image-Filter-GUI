# -*- coding: utf-8 -*-
"""工作台配套液态玻璃窗口：统一标题、内容分区、光学高光边框和固定操作栏。"""
import base64
from html import escape
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread

from PySide6.QtCore import QEvent, QPoint, QRectF, Qt, QTimer, QUrl
from PySide6.QtGui import (QBrush, QColor, QDesktopServices, QGuiApplication, QImage,
                           QKeySequence, QLinearGradient, QPainter, QPainterPath,
                           QPen, QPixmap, QShortcut)
from PySide6.QtWidgets import (QAbstractItemDelegate, QAbstractItemView, QApplication, QDialog, QFrame,
                               QHBoxLayout, QLabel, QLineEdit, QListWidget, QPushButton,
                               QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget)
from qfluentwidgets import (ComboBox, PrimaryPushButton, PushButton, SearchLineEdit,
                            TransparentPushButton, isDarkTheme, setCustomStyleSheet)
import cds_tokens as T
import glass_engine as GE
GE.patch_qfluent_stylesheet_manager()
import update_check


def _rounded_app_pixmap(size: int = 56, radius: int = 13, dpr: float = 0.0) -> QPixmap:
    """加载内嵌高清应用图标并裁剪平滑抗锯齿圆角（复用 icon_embed 统一缓存）。"""
    from icon_embed import get_app_pixmap
    if dpr <= 0:
        scr = QGuiApplication.primaryScreen()
        dpr = float(scr.devicePixelRatio()) if scr is not None else 1.0
    return get_app_pixmap(size=size, dpr=dpr, radius_ratio=float(radius) / max(1.0, float(size)))


class DialogHeader(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._press_gpos: QPoint | None = None
        self._drag_origin: QPoint | None = None
        self._dragging = False

    def mouseDoubleClickEvent(self, event):
        win = self.window()
        if event.button() == Qt.LeftButton and getattr(win, 'resizable', False):
            if hasattr(win, '_toggle_maximize'):
                win._toggle_maximize()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            win = self.window()
            # 靠近窗口边缘 6px 时交给顶层窗口做缩放，避免阻断顶边缩放手势
            if getattr(win, 'resizable', False) and not win.isMaximized():
                if hasattr(win, '_hit_resize_edges'):
                    pt_w = self.mapTo(win, event.position().toPoint())
                    edges = win._hit_resize_edges(pt_w)
                    if edges and win.windowHandle() and win.windowHandle().startSystemResize(edges):
                        event.accept()
                        return
            self._press_gpos = event.globalPosition().toPoint()
            self._drag_origin = win.frameGeometry().topLeft()
            self._dragging = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._press_gpos is not None and (event.buttons() & Qt.LeftButton):
            cur = event.globalPosition().toPoint()
            if not self._dragging and (cur - self._press_gpos).manhattanLength() >= 4:
                self._dragging = True
                win = self.window()
                if win.isMaximized() and hasattr(win, '_toggle_maximize'):
                    # 最大化拖动还原：按点击点在原宽度的比例把还原后的窗口对齐到光标下方，杜绝突兀跳远
                    old_geo = win.frameGeometry()
                    ratio_x = (cur.x() - old_geo.left()) / max(1.0, float(old_geo.width()))
                    local_y = max(8, min(32, cur.y() - old_geo.top()))
                    win._toggle_maximize()
                    new_w = max(200, win.width())
                    win.move(int(round(cur.x() - new_w * ratio_x)), cur.y() - local_y)
                    self._drag_origin = win.frameGeometry().topLeft()
                if win.windowHandle() and win.windowHandle().startSystemMove():
                    self._press_gpos = None
                    self._dragging = False
                    event.accept()
                    return
            if self._dragging and self._drag_origin is not None:
                self.window().move(self._drag_origin + (cur - self._press_gpos))
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._press_gpos = None
        self._drag_origin = None
        self._dragging = False
        super().mouseReleaseEvent(event)


class _GlassCardFrame(QFrame):
    """带顶部镜面高光线与细腻折射描边的 Apple 玻璃分组卡片。"""

    def __init__(self, parent=None, *, radius: float = 12.0, elevated: bool = False):
        super().__init__(parent)
        self._radius = float(radius)
        self._elevated = bool(elevated)
        self.setAttribute(Qt.WA_StyledBackground, False)

    def paintEvent(self, _event):
        dark = isDarkTheme()
        p = QPainter(self)
        GE.paint_glass_surface(
            p, self.rect(), dark,
            radius=self._radius,
            fill_color=T.c(dark, T.T.glass_elevated if self._elevated else T.T.glass_card),
            top_specular=True,
            elevated=False,
            accent_rgb=T.accent_rgb(dark),
        )


class WorkbenchDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint)
        self.setModal(True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setObjectName('dialogWindow')
        self.widget = self
        self.vBoxLayout = QVBoxLayout(self)
        self.vBoxLayout.setContentsMargins(0, 0, 0, 0)
        self.vBoxLayout.setSpacing(0)
        self.viewLayout = QVBoxLayout()
        self.viewLayout.setContentsMargins(24, 20, 24, 20)
        self.viewLayout.setSpacing(14)
        self.vBoxLayout.addLayout(self.viewLayout, 1)
        self.footer = QFrame(self)
        self.footer.setObjectName('dialogFooter')
        row = QHBoxLayout(self.footer)
        row.setContentsMargins(24, 14, 24, 14)
        self.footer_hint = QLabel('Esc 关闭', self.footer)
        self.footer_hint.setObjectName('mutedText')
        row.addWidget(self.footer_hint)
        row.addStretch()
        self.cancelButton = PushButton('取消', self.footer)
        self.yesButton = PrimaryPushButton('确定', self.footer)
        self._enter_confirms = False
        for button in (self.cancelButton, self.yesButton):
            button.setMinimumWidth(92)
            button.setFixedHeight(34)
            button.setAutoDefault(False)
            button.setDefault(False)
        row.addWidget(self.cancelButton)
        row.addWidget(self.yesButton)
        self.vBoxLayout.addWidget(self.footer)
        self.cancelButton.clicked.connect(self.reject)
        self.yesButton.clicked.connect(self._confirm)
        self._centered_once = False
        self._deregistered = False
        self._in_theme_refresh = False
        self._edge_margin = 6
        self._edge_filter_installed = False
        self._edge_cursor_active = False
        self.setMouseTracking(True)
        self.finished.connect(self._on_finished_cleanup)
        self._escape = QShortcut(QKeySequence('Esc'), self)
        self._escape.setContext(Qt.WidgetWithChildrenShortcut)
        self._escape.activated.connect(self._on_escape)

    def _install_edge_filter(self):
        if self._edge_filter_installed or not getattr(self, 'resizable', False):
            return
        qapp = QApplication.instance()
        if qapp is not None:
            qapp.installEventFilter(self)
            self._edge_filter_installed = True

    def _remove_edge_filter(self):
        if self._edge_cursor_active:
            try:
                QApplication.restoreOverrideCursor()
            except Exception:
                pass
            self._edge_cursor_active = False
        if self._edge_filter_installed:
            qapp = QApplication.instance()
            if qapp is not None:
                try:
                    qapp.removeEventFilter(self)
                except RuntimeError:
                    pass
            self._edge_filter_installed = False

    def _set_edge_cursor(self, edges):
        if edges:
            cur_shape = self._cursor_for_edges(edges)
            if self._edge_cursor_active:
                QApplication.changeOverrideCursor(cur_shape)
            else:
                QApplication.setOverrideCursor(cur_shape)
                self._edge_cursor_active = True
        elif self._edge_cursor_active:
            QApplication.restoreOverrideCursor()
            self._edge_cursor_active = False

    def eventFilter(self, watched, event):
        if getattr(self, 'resizable', False) and self.isVisible() and not self.isMaximized():
            etype = event.type()
            if etype in (QEvent.MouseMove, QEvent.HoverMove, QEvent.MouseButtonPress):
                if isinstance(watched, QWidget):
                    try:
                        if watched.window() is self:
                            if etype == QEvent.HoverMove:
                                gpos = watched.mapToGlobal(event.position().toPoint())
                            else:
                                gpos = event.globalPosition().toPoint()
                            pt = self.mapFromGlobal(gpos)
                            edges = self._hit_resize_edges(pt)
                            if etype == QEvent.MouseButtonPress and event.button() == Qt.LeftButton and edges:
                                if self.windowHandle() and self.windowHandle().startSystemResize(edges):
                                    self._set_edge_cursor(Qt.Edges())
                                    return True
                            elif etype in (QEvent.MouseMove, QEvent.HoverMove) and not (QApplication.mouseButtons() & Qt.LeftButton):
                                self._set_edge_cursor(edges)
                        elif self._edge_cursor_active:
                            self._set_edge_cursor(Qt.Edges())
                    except RuntimeError:
                        self._set_edge_cursor(Qt.Edges())
            elif etype in (QEvent.Leave, QEvent.WindowDeactivate, QEvent.ApplicationDeactivate):
                if watched is self or etype == QEvent.ApplicationDeactivate:
                    self._set_edge_cursor(Qt.Edges())
        elif self._edge_cursor_active:
            self._set_edge_cursor(Qt.Edges())
        return super().eventFilter(watched, event)

    def _hit_resize_edges(self, pos: QPoint):
        if not getattr(self, 'resizable', False) or self.isMaximized():
            return Qt.Edges()
        m = self._edge_margin
        w, h = self.width(), self.height()
        edges = Qt.Edges()
        if pos.x() <= m:
            edges |= Qt.LeftEdge
        elif pos.x() >= w - m:
            edges |= Qt.RightEdge
        if pos.y() <= m:
            edges |= Qt.TopEdge
        elif pos.y() >= h - m:
            edges |= Qt.BottomEdge
        return edges

    @staticmethod
    def _cursor_for_edges(edges):
        left = bool(edges & Qt.LeftEdge)
        right = bool(edges & Qt.RightEdge)
        top = bool(edges & Qt.TopEdge)
        bottom = bool(edges & Qt.BottomEdge)
        if (left and top) or (right and bottom):
            return Qt.SizeFDiagCursor
        if (right and top) or (left and bottom):
            return Qt.SizeBDiagCursor
        if left or right:
            return Qt.SizeHorCursor
        if top or bottom:
            return Qt.SizeVerCursor
        return Qt.ArrowCursor

    def _toggle_maximize(self):
        if not getattr(self, 'resizable', False):
            return
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def _sync_maximized_chrome(self):
        is_max = self.isMaximized()
        for part_name in ('_header_frame', 'footer'):
            part = getattr(self, part_name, None)
            if part is not None:
                part.setProperty('maximized', 'true' if is_max else 'false')
                st = part.style()
                if st is not None:
                    st.unpolish(part)
                    st.polish(part)
        max_btn = getattr(self, 'maxButton', None)
        if max_btn is not None:
            max_btn.setText('❐' if is_max else '□')
            max_btn.setToolTip('还原窗口' if is_max else '最大化窗口')
        self.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange:
            self._sync_maximized_chrome()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and getattr(self, 'resizable', False) and not self.isMaximized():
            edges = self._hit_resize_edges(event.position().toPoint())
            if edges and self.windowHandle() and self.windowHandle().startSystemResize(edges):
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if getattr(self, 'resizable', False) and not self.isMaximized():
            edges = self._hit_resize_edges(event.position().toPoint())
            self.setCursor(self._cursor_for_edges(edges) if edges else Qt.ArrowCursor)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if getattr(self, 'resizable', False):
            self.unsetCursor()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        dark = isDarkTheme()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rf = QRectF(self.rect())
        if rf.width() <= 2 or rf.height() <= 2:
            return
        # 透明圆角无边框弹窗：最大化铺满直角，常态 12px 抗锯齿圆角与柔和实底天光过渡（免冗余全窗光网缓存）
        is_max = self.isMaximized()
        rad = 0.0 if is_max else 12.0
        inner = rf if is_max else rf.adjusted(0.5, 0.5, -0.5, -0.5)
        clip = QPainterPath()
        if rad > 0:
            clip.addRoundedRect(inner, rad, rad)
        else:
            clip.addRect(inner)
        p.save()
        p.setClipPath(clip)
        base_col = GE.parse_color(T.c(dark, T.T.surface0 if not dark else T.T.root_bg))
        base_col.setAlpha(252 if not dark else 250)
        p.fillRect(rf, base_col)
        sheen = QLinearGradient(0, 0, 0, rf.height())
        if dark:
            sheen.setColorAt(0.0, QColor(255, 255, 255, 10))
            sheen.setColorAt(0.28, QColor(255, 255, 255, 2))
            sheen.setColorAt(1.0, QColor(0, 0, 0, 12))
        else:
            sheen.setColorAt(0.0, QColor(255, 255, 255, 42))
            sheen.setColorAt(0.35, QColor(255, 255, 255, 8))
            sheen.setColorAt(1.0, QColor(0, 0, 0, 4))
        p.fillRect(rf, QBrush(sheen))
        p.restore()
        if not is_max:
            rim = GE.parse_color(T.c(dark, T.T.border_strong))
            p.setPen(QPen(rim, 1.0))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(inner, rad, rad)
            # 顶部精致镜面内高光，提升无边框浮层窗的立体景深感
            spec = QColor(255, 255, 255, 42 if dark else 175)
            p.setPen(QPen(spec, 1.0))
            p.drawLine(QPointF(inner.left() + rad, inner.top() + 1.0), QPointF(inner.right() - rad, inner.top() + 1.0))

    def _on_escape(self):
        # 表格/列表单元格正在编辑时，按 Esc 仅取消当前编辑而不关闭整个弹窗
        for view in self.findChildren(QAbstractItemView):
            if view.state() == QAbstractItemView.EditingState:
                editor = self.focusWidget()
                if editor is None or editor is view or editor is view.viewport() or not view.isAncestorOf(editor):
                    idx = view.currentIndex()
                    editor = view.indexWidget(idx) if idx.isValid() else None
                if editor is not None and editor is not view and editor is not view.viewport() and view.isAncestorOf(editor):
                    try:
                        view.closeEditor(editor, QAbstractItemDelegate.RevertModelCache)
                        view.setFocus()
                        return
                    except Exception:
                        pass
                try:
                    view.setFocus()
                except Exception:
                    pass
                return
        # 搜索框等可编辑单行输入非空时，按 Esc 优先清空内容而非误关弹窗
        fw = self.focusWidget()
        if isinstance(fw, QLineEdit) and fw.isVisible() and not fw.isReadOnly() and fw.text():
            fw.clear()
            return
        self.reject()

    def show_toast(self, text: str, kind: str = 'ok'):
        """在弹窗内部显示右下角液态玻璃轻提示，不遮挡标题栏与关闭按钮。"""
        try:
            from cds_widgets import CDSToast
            return CDSToast.show(self, text, kind)
        except Exception:
            return None

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and event.modifiers() in (Qt.NoModifier, Qt.KeypadModifier):
            fw = self.focusWidget()
            if isinstance(fw, QPushButton) and fw.isVisible() and fw.isEnabled():
                fw.click()
                event.accept()
                return
            if getattr(self, '_enter_confirms', False) and self.yesButton.isVisible() and self.yesButton.isEnabled():
                self.yesButton.click()
                event.accept()
                return
            event.accept()
            return
        super().keyPressEvent(event)

    def _confirm(self):
        if self.validate() and self.result() != QDialog.Accepted:
            self.accept()

    def validate(self):
        return True

    def _on_finished_cleanup(self, *_args):
        self._remove_edge_filter()
        self._cleanup_toasts()
        if not getattr(self, '_deregistered', False):
            self._deregistered = True
            GE.deregister_qfluent_tree(self)

    def _cleanup_toasts(self, *_args):
        try:
            from cds_widgets import CDSToast
            CDSToast.close_for_host(self)
        except Exception:
            pass

    def resizeEvent(self, event):
        super().resizeEvent(event)
        try:
            from cds_widgets import CDSToast
            CDSToast._layout_stack(self)
        except Exception:
            pass

    def hideEvent(self, event):
        self._remove_edge_filter()
        super().hideEvent(event)

    def closeEvent(self, event):
        self._on_finished_cleanup()
        super().closeEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self._install_edge_filter()
        GE.apply_window_glass(self, isDarkTheme())
        if not getattr(self, '_centered_once', False):
            self._centered_once = True
            parent = self.parentWidget()
            if parent:
                center = parent.mapToGlobal(parent.rect().center())
                x = center.x() - self.width() // 2
                y = center.y() - self.height() // 2
                screen = parent.screen() or self.screen() or QGuiApplication.primaryScreen()
                if screen is not None:
                    avail = screen.availableGeometry()
                    x = max(avail.left(), min(x, avail.right() - self.width() + 1))
                    y = max(avail.top(), min(y, avail.bottom() - self.height() + 1))
                self.move(x, y)


def section(title, description='', parent=None):
    frame = _GlassCardFrame(parent, radius=12.0)
    frame.setObjectName('settingsSection')
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(18, 16, 18, 18)
    layout.setSpacing(12)
    label = QLabel(title, frame)
    label.setObjectName('sectionTitle')
    layout.addWidget(label)
    if description:
        hint = QLabel(description, frame)
        hint.setWordWrap(True)
        hint.setObjectName('mutedText')
        layout.addWidget(hint)
    return frame, layout


def navigation(dialog, entries):
    """entries: [(标题, 页面)]，页面在自身内部处理滚动。"""
    body = QWidget(dialog)
    layout = QHBoxLayout(body)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(20)
    nav = QListWidget(body)
    nav.setObjectName('dialogNavigation')
    nav.setFixedWidth(148)
    nav.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    stack = QStackedWidget(body)
    for title, page in entries:
        nav.addItem(title)
        stack.addWidget(page)
    nav.currentRowChanged.connect(stack.setCurrentIndex)
    nav.setCurrentRow(0)
    layout.addWidget(nav)
    layout.addWidget(stack, 1)
    dialog.navigation = nav
    dialog.page_stack = stack
    return body


def _spin_arrow_urls(color_hex):
    """生成并缓存 QSpinBox 上下小三角 PNG 文件路径（原子落盘防并发冲突）。"""
    import os
    import tempfile
    from pathlib import Path
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QColor, QImage, QPainter, QPen
    cache = getattr(_spin_arrow_urls, '_cache', {})
    if color_hex in cache and all(Path(p).exists() and Path(p).stat().st_size > 0 for p in cache[color_hex]):
        return cache[color_hex]
    base = Path(tempfile.gettempdir()) / 'ad_filter_spin_icons'
    try:
        base.mkdir(parents=True, exist_ok=True)
        safe = ''.join(ch for ch in color_hex if ch.isalnum()) or 'default'
        paths = []
        for direction in ('up', 'down'):
            out = base / f'arrow_{direction}_{safe}.png'
            if out.exists() and out.stat().st_size > 0:
                paths.append(out.as_posix())
                continue
            img = QImage(16, 16, QImage.Format_ARGB32_Premultiplied)
            img.fill(Qt.transparent)
            p = QPainter(img)
            p.setRenderHint(QPainter.Antialiasing)
            pen = QPen(QColor(color_hex), 2.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            p.setPen(pen)
            if direction == 'up':
                p.drawPolyline([QPointF(3.5, 10.2), QPointF(8.0, 5.6), QPointF(12.5, 10.2)])
            else:
                p.drawPolyline([QPointF(3.5, 5.8), QPointF(8.0, 10.4), QPointF(12.5, 5.8)])
            p.end()
            fd, tmp_name = tempfile.mkstemp(dir=str(base), prefix=f'arrow_{direction}_', suffix='.tmp')
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                if not img.save(str(tmp_path), 'PNG'):
                    tmp_path.unlink(missing_ok=True)
                    return ('', '')
                os.replace(tmp_path, out)
            finally:
                tmp_path.unlink(missing_ok=True)
            paths.append(out.as_posix())
    except OSError:
        return ('', '')
    cache[color_hex] = (paths[0], paths[1])
    _spin_arrow_urls._cache = cache
    return cache[color_hex]


def refresh_dialog_theme(dialog):
    """刷新配套弹窗的表面、统一 8px 圆角按钮体系与输入控件样式（可安全重复调用）。"""
    dark = isDarkTheme()
    GE.apply_window_glass(dialog, dark)
    c = lambda token: T.c(dark, token)
    text, muted, border = c(T.T.text), c(T.T.text_2), c(T.T.border)
    accent = c(T.T.clay)
    accent_hover = c(T.CLAY_HOVER)
    on_accent = c(T.T.text_on_clay)
    glass_bar = c(T.T.surface0 if not dark else T.T.glass_bar)
    glass_card = c(T.T.glass_card)
    glass_input = c(T.T.seg_track) if dark else 'rgba(255,255,255,0.92)'
    sec_bg = 'rgba(255,255,255,0.06)' if dark else 'rgba(255,255,255,0.90)'
    sec_hover = c(T.T.hover)
    dis_bg = 'rgba(255,255,255,0.05)' if dark else 'rgba(28,24,20,0.05)'
    dis_fg = 'rgba(255,255,255,0.32)' if dark else 'rgba(28,24,20,0.34)'
    border_clay = c(T.T.border_clay)
    border_strong = c(T.T.border_strong)
    spin_btn_bg = 'rgba(255,255,255,0.03)' if dark else 'rgba(0,0,0,0.02)'
    up_url, dn_url = _spin_arrow_urls(muted)
    up_arrow_qss = f'QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ width:8px; height:8px; image:url("{up_url}"); }}' if up_url else ''
    dn_arrow_qss = f'QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ width:8px; height:8px; image:url("{dn_url}"); }}' if dn_url else ''
    table_hdr_bg = 'rgba(255,255,255,0.05)' if dark else 'rgba(248,246,242,0.90)'
    table_sel_bg = c(T.T.clay_fill)
    menu_qss = GE.glass_menu_qss(dark)
    tip_qss = GE.glass_tooltip_qss(dark)
    dialog.setStyleSheet(
        f'QDialog#dialogWindow {{ background:transparent; border:none; }}'
        f'QLabel {{ color:{text}; font-family:"Microsoft YaHei UI"; background:transparent; }}'
        f'CaptionLabel, QLabel#mutedText {{ color:{muted}; font-size:12px; }}'
        f'QLabel#sectionTitle {{ font-size:14px; font-weight:600; }}'
        f'QLabel#dialogTitle {{ font-size:19px; font-weight:600; }}'
        f'QFrame#settingsSection {{ background:transparent; border:none; }}'
        f'QFrame#dialogHeader {{ background:{glass_bar}; border-bottom:1px solid {border}; margin:1px 1px 0 1px;'
        f' border-top-left-radius:11px; border-top-right-radius:11px; }}'
        f'QFrame#dialogHeader[maximized="true"] {{ margin:0; border-top-left-radius:0; border-top-right-radius:0; }}'
        f'QFrame#dialogFooter {{ background:{glass_bar}; border-top:1px solid {border}; margin:0 1px 1px 1px;'
        f' border-bottom-left-radius:11px; border-bottom-right-radius:11px; }}'
        f'QFrame#dialogFooter[maximized="true"] {{ margin:0; border-bottom-left-radius:0; border-bottom-right-radius:0; }}'
        f'QListWidget {{ background:{glass_card}; border:1px solid {border}; border-radius:10px; padding:4px; color:{text}; outline:none; }}'
        f'QListWidget::item {{ padding:6px 10px; border-radius:6px; margin:1px 0; }}'
        f'QListWidget::item:hover {{ background:{c(T.T.hover)}; }}'
        f'QListWidget::item:selected {{ background:{c(T.T.clay_fill)}; color:{accent}; font-weight:600; }}'
        f'QListWidget#dialogNavigation {{ background:{glass_card}; border:1px solid {border}; border-radius:12px; padding:6px; color:{text}; outline:none; }}'
        f'QListWidget#dialogNavigation::item {{ padding:10px 10px; border-radius:8px; margin:2px 0; }}'
        f'QListWidget#dialogNavigation::item:hover {{ background:{c(T.T.hover)}; }}'
        f'QListWidget#dialogNavigation::item:selected {{ background:{c(T.T.clay_fill)}; color:{accent}; font-weight:600; border:1px solid {border_clay}; }}'
        f'QPushButton#dialogClose, QPushButton#dialogMax {{ background:transparent; border:1px solid transparent; border-radius:8px; color:{muted}; font-size:18px; outline:none; }}'
        f'QPushButton#dialogClose {{ font-size:20px; }}'
        f'QPushButton#dialogClose:hover, QPushButton#dialogMax:hover {{ background:{c(T.T.hover)}; border-color:{border}; color:{text}; }}'
        f'QTableWidget {{ background:{glass_card}; alternate-background-color:{c(T.T.seg_track)}; color:{text};'
        f' border:1px solid {border}; border-radius:10px; outline:none; gridline-color:transparent; }}'
        f'QTableWidget::item {{ padding:4px 8px; border:none; }}'
        f'QTableWidget::item:hover {{ background:{c(T.T.hover)}; }}'
        f'QTableWidget::item:selected {{ background:{table_sel_bg}; color:{text}; }}'
        f'QHeaderView::section {{ background:{table_hdr_bg}; color:{muted}; font-size:12px; font-weight:600;'
        f' padding:7px 8px; border:none; border-bottom:1px solid {border}; }}'
        f'QLineEdit {{ background:{glass_input}; color:{text};'
        f' border:1px solid {border};'
        f' border-radius:8px; padding:6px 10px; selection-background-color:{accent}; }}'
        f'QLineEdit:focus {{ border:1px solid {accent}; background:{c(T.T.surface2)}; }}'
        f'QLineEdit:disabled {{ background:{dis_bg}; color:{dis_fg}; border-color:{c(T.T.border_soft)}; }}'
        f'QSpinBox, QDoubleSpinBox {{ background:{glass_input}; color:{text};'
        f' border:1px solid {border};'
        f' border-radius:8px; min-height:20px; padding:5px 24px 5px 10px; }}'
        f'QSpinBox:focus, QDoubleSpinBox:focus {{ border:1px solid {accent}; background:{c(T.T.surface2)}; }}'
        f'QSpinBox:disabled, QDoubleSpinBox:disabled {{ background:{dis_bg}; color:{dis_fg}; border-color:{c(T.T.border_soft)}; }}'
        f'QSpinBox::up-button, QDoubleSpinBox::up-button {{ subcontrol-origin:border; subcontrol-position:top right;'
        f' width:22px; border-left:1px solid {border}; border-bottom:1px solid {c(T.T.border_soft)}; border-top-right-radius:7px; background:{spin_btn_bg}; }}'
        f'QSpinBox::down-button, QDoubleSpinBox::down-button {{ subcontrol-origin:border; subcontrol-position:bottom right;'
        f' width:22px; border-left:1px solid {border}; border-bottom-right-radius:7px; background:{spin_btn_bg}; }}'
        f'QSpinBox::up-button:hover, QDoubleSpinBox::up-button:hover,'
        f'QSpinBox::down-button:hover, QDoubleSpinBox::down-button:hover {{ background:{c(T.T.hover)}; }}'
        f'{up_arrow_qss}{dn_arrow_qss}'
        f'QScrollArea {{ background:transparent; border:none; margin:0 1px; }}'
        f'QScrollArea > QWidget > QWidget {{ background:transparent; border:none; }}'
        f'QScrollBar:vertical {{ background:transparent; width:8px; margin:4px 2px 4px 0; }}'
        f'QScrollBar::handle:vertical {{ background:{c(T.T.border_strong)}; min-height:28px; border-radius:4px; }}'
        f'QScrollBar::handle:vertical:hover {{ background:{muted}; }}'
        f'QScrollBar:horizontal {{ background:transparent; height:8px; margin:0 2px 2px 2px; }}'
        f'QScrollBar::handle:horizontal {{ background:{c(T.T.border_strong)}; min-width:28px; border-radius:4px; }}'
        f'QScrollBar::handle:horizontal:hover {{ background:{muted}; }}'
        f'QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,'
        f'QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical,'
        f'QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,'
        f'QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background:none; height:0px; width:0px; }}'
        f'{menu_qss}{tip_qss}'
    )
    primary_qss = (
        f'PrimaryPushButton {{ background:{accent};'
        f' color:{on_accent}; border:1px solid {accent};'
        f' border-radius:8px; padding:5px 16px; font-weight:600; outline:none; }}'
        f'PrimaryPushButton:hover {{ background:{accent_hover}; border-color:{accent_hover}; }}'
        f'PrimaryPushButton:pressed {{ background:{accent}; border-color:{accent}; }}'
        f'PrimaryPushButton:disabled {{ background:{dis_bg}; color:{dis_fg}; border-color:{border}; }}'
    )
    secondary_push_qss = (
        f'PushButton {{ background:{sec_bg}; color:{text}; border:1px solid {border};'
        f' border-radius:8px; padding:5px 14px; font-weight:500; outline:none; }}'
        f'PushButton:hover {{ background:{sec_hover}; border-color:{border_strong}; }}'
        f'PushButton:pressed {{ background:{sec_hover}; }}'
        f'PushButton:disabled {{ background:{dis_bg}; color:{dis_fg}; border-color:{border}; }}'
    )
    secondary_trans_qss = (
        f'TransparentPushButton {{ background:{sec_bg}; color:{text}; border:1px solid {border};'
        f' border-radius:8px; padding:5px 14px; font-weight:500; outline:none; }}'
        f'TransparentPushButton:hover {{ background:{sec_hover}; border-color:{border_strong}; }}'
        f'TransparentPushButton:pressed {{ background:{sec_hover}; }}'
        f'TransparentPushButton:disabled {{ background:{dis_bg}; color:{dis_fg}; border-color:{border}; }}'
    )
    inp_qss = (
        f'ComboBox, SearchLineEdit {{ background:{glass_input}; color:{text};'
        f' border:1px solid {border}; border-radius:8px; padding:4px 10px; outline:none; }}'
        f'ComboBox {{ padding:4px 30px 4px 12px; }}'
        f'SearchLineEdit {{ padding:4px 58px 4px 10px; }}'
        f'ComboBox:hover, SearchLineEdit:hover {{ border-color:{border_strong}; }}'
        f'ComboBox:focus, SearchLineEdit:focus {{ border-color:{accent}; background:{c(T.T.surface2)}; }}'
        f'ComboBox::drop-down {{ border:none; width:24px; }}'
    )
    if not getattr(dialog, '_custom_yes_style', False):
        setCustomStyleSheet(dialog.yesButton, primary_qss, primary_qss)
        GE.set_primary_button_icon_colors(dialog.yesButton, on_accent, dis_fg)
    # 统一弹窗内全部按钮（主按钮 / 次要按钮）与下拉/搜索框为一致圆角与图标配色风格
    for btn in dialog.findChildren(PushButton):
        if btn.objectName() == 'dialogClose':
            continue
        if isinstance(btn, PrimaryPushButton):
            if btn is dialog.yesButton or getattr(btn, '_custom_primary_style', False):
                continue
            setCustomStyleSheet(btn, primary_qss, primary_qss)
            GE.set_primary_button_icon_colors(btn, on_accent, dis_fg)
            continue
        compact = (btn.maximumHeight() <= 28) or (btn.height() <= 28 and btn.isVisible())
        if compact:
            cls_name = 'TransparentPushButton' if isinstance(btn, TransparentPushButton) else 'PushButton'
            c_push = (
                f'{cls_name} {{ background:{sec_bg}; color:{text}; border:1px solid {border};'
                f' border-radius:6px; padding:0 10px; font-size:12px; font-weight:500; outline:none; }}'
                f'{cls_name}:hover {{ background:{sec_hover}; border-color:{border_strong}; }}'
                f'{cls_name}:pressed {{ background:{sec_hover}; }}'
                f'{cls_name}:disabled {{ background:{dis_bg}; color:{dis_fg}; border-color:{border}; }}'
            )
            setCustomStyleSheet(btn, c_push, c_push)
            continue
        qss = secondary_trans_qss if isinstance(btn, TransparentPushButton) else secondary_push_qss
        setCustomStyleSheet(btn, qss, qss)
    for w in dialog.findChildren(ComboBox) + dialog.findChildren(SearchLineEdit):
        setCustomStyleSheet(w, inp_qss, inp_qss)
    if hasattr(dialog, 'refresh_custom_theme') and not getattr(dialog, '_in_theme_refresh', False):
        dialog._in_theme_refresh = True
        try:
            dialog.refresh_custom_theme()
        finally:
            dialog._in_theme_refresh = False
    dialog.update()


def style_dialog(dialog):
    refresh_dialog_theme(dialog)
    if getattr(dialog, '_chrome_built', False):
        return
    dialog._chrome_built = True
    # 将旧版正文中的标题与说明移到固定页头，其余内容可滚动。
    title = dialog.viewLayout.takeAt(0).widget()
    title.setObjectName('dialogTitle')
    dialog.setWindowTitle(title.text())
    header = DialogHeader(dialog)
    header.setObjectName('dialogHeader')
    dialog._header_frame = header
    row = QHBoxLayout(header)
    row.setContentsMargins(24, 16, 18, 16)
    row.setSpacing(6)
    words = QVBoxLayout()
    words.setSpacing(5)
    words.addWidget(title)
    first = dialog.viewLayout.itemAt(0)
    if first and isinstance(first.widget(), QLabel) and getattr(dialog, 'header_description', True):
        subtitle = dialog.viewLayout.takeAt(0).widget()
        subtitle.setObjectName('mutedText')
        subtitle.setWordWrap(True)
        words.addWidget(subtitle)
    row.addLayout(words, 1)
    if getattr(dialog, 'resizable', False):
        dialog.maxButton = QPushButton('□', header)
        dialog.maxButton.setObjectName('dialogMax')
        dialog.maxButton.setAccessibleName('最大化或还原窗口')
        dialog.maxButton.setToolTip('最大化窗口')
        dialog.maxButton.setCursor(Qt.PointingHandCursor)
        dialog.maxButton.setFixedSize(32, 32)
        dialog.maxButton.setAutoDefault(False)
        dialog.maxButton.setDefault(False)
        dialog.maxButton.clicked.connect(dialog._toggle_maximize)
        row.addWidget(dialog.maxButton, 0, Qt.AlignTop)
    dialog.closeButton = QPushButton('×', header)
    dialog.closeButton.setObjectName('dialogClose')
    dialog.closeButton.setAccessibleName('关闭窗口')
    dialog.closeButton.setCursor(Qt.PointingHandCursor)
    dialog.closeButton.setFixedSize(32, 32)
    dialog.closeButton.setAutoDefault(False)
    dialog.closeButton.setDefault(False)
    dialog.closeButton.clicked.connect(dialog.reject)
    for btn in dialog.findChildren(QPushButton):
        if not btn.isDefault():
            btn.setAutoDefault(False)
    row.addWidget(dialog.closeButton, 0, Qt.AlignTop)
    content = QWidget(dialog)
    dialog.vBoxLayout.removeItem(dialog.viewLayout)
    dialog.viewLayout.setParent(None)
    content.setLayout(dialog.viewLayout)
    if getattr(dialog, 'use_outer_scroll', True):
        scroll = QScrollArea(dialog)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        dialog.content_scroll = scroll
        dialog.vBoxLayout.insertWidget(0, scroll, 1)
    else:
        dialog.content_scroll = None
        dialog.vBoxLayout.insertWidget(0, content, 1)
    dialog.vBoxLayout.insertWidget(0, header)
    parent = dialog.parentWidget()
    screen = (parent.screen() if parent else None) or dialog.screen() or QGuiApplication.primaryScreen()
    if screen is not None:
        available = screen.availableGeometry()
    elif parent is not None:
        available = parent.geometry()
    else:
        available = dialog.geometry()
    pref_w = getattr(dialog, 'preferred_width', 0) or dialog.width()
    width = max(320, min(pref_w, available.width() - 40))
    height = max(200, min(getattr(dialog, 'preferred_height', 660), available.height() - 48))
    if getattr(dialog, 'resizable', False):
        min_w = min(width, getattr(dialog, 'min_width', width))
        min_h = min(height, getattr(dialog, 'min_height', 0))
        dialog.setMinimumSize(max(320, min_w), max(0, min_h))
        dialog.setMaximumSize(16777215, 16777215)
    else:
        dialog.setMinimumWidth(width)
        dialog.setMinimumHeight(0)
        dialog.setMaximumWidth(width)
        dialog.setMaximumHeight(height)
    dialog.resize(width, height)


class AboutDialog(WorkbenchDialog):
    """Apple 液态玻璃版「关于」窗口：品牌视觉主卡 + 引擎/隐私概览条 + 在线更新检查与快捷入口。"""

    def __init__(self, parent, version):
        super().__init__(parent)
        self.setFixedWidth(568)
        self.preferred_height = 502
        ver = str(version).lstrip('vV')
        self.version = ver
        self.header_description = False
        self._last_status_role = 'gray'
        self._last_link_info = None
        self.viewLayout.setContentsMargins(22, 16, 22, 14)
        self.viewLayout.setSpacing(12)

        # 页头标题（由 style_dialog 提取至顶部可拖拽栏）
        self.viewLayout.addWidget(QLabel('关于广告图过滤', self))

        # ---- 1. 品牌主视觉玻璃卡片 ----
        hero = _GlassCardFrame(self, radius=14.0, elevated=True)
        hero.setObjectName('aboutHeroCard')
        hero_row = QHBoxLayout(hero)
        hero_row.setContentsMargins(16, 15, 16, 15)
        hero_row.setSpacing(14)

        self.icon_label = QLabel(hero)
        self.icon_label.setFixedSize(56, 56)
        self._icon_dpr = 0.0
        self._refresh_app_icon()
        hero_row.addWidget(self.icon_label, 0, Qt.AlignTop)

        brand_col = QVBoxLayout()
        brand_col.setContentsMargins(0, 0, 0, 0)
        brand_col.setSpacing(5)
        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)
        self._app_title_lbl = QLabel('广告图过滤', hero)
        self._app_en_lbl = QLabel('Ad Image Filter GUI', hero)
        title_row.addWidget(self._app_title_lbl)
        title_row.addWidget(self._app_en_lbl, 0, Qt.AlignBottom)
        title_row.addStretch()
        brand_col.addLayout(title_row)

        self._tagline_lbl = QLabel('本地批量筛查相册引流广告、推广水印与二维码，支持可逆隔离审查。', hero)
        self._tagline_lbl.setWordWrap(True)
        brand_col.addWidget(self._tagline_lbl)

        badge_row = QHBoxLayout()
        badge_row.setContentsMargins(0, 3, 0, 0)
        badge_row.setSpacing(6)
        self.version_label = QLabel(f'版本 v{ver}', hero)
        self.version_label.setObjectName('versionBadge')
        self.version_label.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        badge_row.addWidget(self.version_label)

        self._offline_pill = QLabel('纯本地离线', hero)
        badge_row.addWidget(self._offline_pill)

        self.license_badge = QLabel('CC BY-NC 4.0', hero)
        self.license_badge.setToolTip('知识共享 署名-非商业性使用 4.0 国际许可协议（CC BY-NC 4.0）')
        badge_row.addWidget(self.license_badge)
        badge_row.addStretch()

        self.copy_version_button = PushButton('复制版本', hero)
        self.copy_version_button.setFixedHeight(28)
        self.copy_version_button.setMinimumWidth(84)
        self.copy_version_button.setCursor(Qt.PointingHandCursor)
        self.copy_version_button.setToolTip('复制当前版本号到剪贴板')
        self.copy_version_button.clicked.connect(self._copy_version)
        badge_row.addWidget(self.copy_version_button)
        brand_col.addLayout(badge_row)
        hero_row.addLayout(brand_col, 1)
        self.viewLayout.addWidget(hero)

        # ---- 2. 三列关键信息玻璃条 ----
        specs_row = QHBoxLayout()
        specs_row.setContentsMargins(0, 0, 0, 0)
        specs_row.setSpacing(8)
        self._spec_labels = []
        self._theme_val_lbl = None
        for head, val in (
            ('识别通道', '文件名·形状·二维码·OCR'),
            ('隐私策略', '零上传 · 本地缓存与隔离'),
            ('当前主题', ''),
        ):
            cell = _GlassCardFrame(self, radius=11.0)
            cell.setObjectName('aboutSpecCard')
            cl = QVBoxLayout(cell)
            cl.setContentsMargins(11, 8, 11, 9)
            cl.setSpacing(3)
            h_lbl = QLabel(head, cell)
            v_lbl = QLabel(val, cell)
            v_lbl.setWordWrap(True)
            cl.addWidget(h_lbl)
            cl.addWidget(v_lbl)
            self._spec_labels.append((h_lbl, v_lbl))
            if head == '当前主题':
                self._theme_val_lbl = v_lbl
            specs_row.addWidget(cell, 1)
        self.viewLayout.addLayout(specs_row)

        # ---- 3. 在线更新检查与快捷入口玻璃卡片 ----
        upd_card = _GlassCardFrame(self, radius=12.0, elevated=True)
        upd_card.setObjectName('aboutUpdateCard')
        upd_lay = QVBoxLayout(upd_card)
        upd_lay.setContentsMargins(16, 13, 16, 13)
        upd_lay.setSpacing(10)

        upd_top = QHBoxLayout()
        upd_top.setContentsMargins(0, 0, 0, 0)
        upd_top.setSpacing(10)
        upd_titles = QVBoxLayout()
        upd_titles.setContentsMargins(0, 0, 0, 0)
        upd_titles.setSpacing(2)
        self._upd_head_lbl = QLabel('版本检查与链接', upd_card)
        self._upd_sub_lbl = QLabel('仅按需请求 GitHub 发行版元数据，下载与替换由你手动确认', upd_card)
        upd_titles.addWidget(self._upd_head_lbl)
        upd_titles.addWidget(self._upd_sub_lbl)
        upd_top.addLayout(upd_titles, 1)

        self.check_button = PrimaryPushButton('检查更新', upd_card)
        self.check_button.setFixedHeight(32)
        self.check_button.setMinimumWidth(92)
        self.check_button.setCursor(Qt.PointingHandCursor)
        self.check_button.clicked.connect(self._check_updates)
        upd_top.addWidget(self.check_button, 0, Qt.AlignVCenter)
        upd_lay.addLayout(upd_top)

        self.status_box = QFrame(upd_card)
        self.status_box.setObjectName('aboutStatusBox')
        status_lay = QHBoxLayout(self.status_box)
        status_lay.setContentsMargins(12, 8, 12, 8)
        status_lay.setSpacing(10)
        self.update_status = QLabel('点击「检查更新」核对 GitHub 最新发行版。', self.status_box)
        self.update_status.setTextFormat(Qt.PlainText)
        self.update_status.setWordWrap(True)
        self.update_status.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        status_lay.addWidget(self.update_status, 1)

        self.update_link = QLabel('', self.status_box)
        self.update_link.setTextFormat(Qt.RichText)
        self.update_link.setTextInteractionFlags(Qt.LinksAccessibleByMouse | Qt.LinksAccessibleByKeyboard)
        self.update_link.setOpenExternalLinks(True)
        self.update_link.hide()
        status_lay.addWidget(self.update_link, 0, Qt.AlignVCenter)
        upd_lay.addWidget(self.status_box)

        links_row = QHBoxLayout()
        links_row.setContentsMargins(0, 2, 0, 0)
        links_row.setSpacing(8)
        self.releases_button = PushButton('GitHub 发行页', upd_card)
        self.releases_button.setFixedHeight(28)
        self.releases_button.setCursor(Qt.PointingHandCursor)
        self.releases_button.setToolTip(update_check.RELEASES_URL)
        self.releases_button.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(update_check.RELEASES_URL)))
        self.data_dir_button = PushButton('打开数据目录', upd_card)
        self.data_dir_button.setFixedHeight(28)
        self.data_dir_button.setCursor(Qt.PointingHandCursor)
        self.data_dir_button.setToolTip('打开本地配置、缓存与日志所在目录')
        self.data_dir_button.clicked.connect(self._open_data_dir)
        links_row.addWidget(self.releases_button)
        links_row.addWidget(self.data_dir_button)
        links_row.addStretch()
        upd_lay.addLayout(links_row)
        self.viewLayout.addWidget(upd_card)
        self.viewLayout.addStretch()

        self.yesButton.hide()
        self.cancelButton.setText('关闭')
        style_dialog(self)

        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.setInterval(1600)
        self._copy_reset_timer.timeout.connect(lambda: self.copy_version_button.setText('复制版本'))

        self._update_timer = QTimer(self)
        self._update_timer.setInterval(80)
        self._update_timer.timeout.connect(self._show_update_result)
        self.finished.connect(self._update_timer.stop)
        self.finished.connect(self._copy_reset_timer.stop)

    def _refresh_app_icon(self):
        dpr = max(1.0, float(self.devicePixelRatioF()))
        if abs(dpr - getattr(self, '_icon_dpr', 0.0)) > 0.05:
            self._icon_dpr = dpr
            self.icon_label.setPixmap(_rounded_app_pixmap(56, 13, dpr))

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_app_icon()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.ScreenChangeInternal, QEvent.DevicePixelRatioChange):
            self._refresh_app_icon()

    def refresh_custom_theme(self):
        dark = isDarkTheme()
        c = lambda tok: T.c(dark, tok)
        accent = c(T.T.clay)
        accent_hover = c(T.CLAY_HOVER)
        on_accent = c(T.T.text_on_clay)
        txt, txt2, txt3 = c(T.T.text), c(T.T.text_2), c(T.T.text_3)

        self._app_title_lbl.setStyleSheet(f'font-size:17px; font-weight:700; color:{txt}; background:transparent;')
        self._app_en_lbl.setStyleSheet(f'font-size:12px; color:{txt3}; background:transparent;')
        self._tagline_lbl.setStyleSheet(f'font-size:12px; color:{txt2}; background:transparent;')
        self.version_label.setStyleSheet(
            f'QLabel#versionBadge {{ {T.glass_pill_qss(dark, "clay", radius=10, pad="2px 10px")}'
            f' font-size:12px; font-weight:600; }}'
        )
        self._offline_pill.setStyleSheet(
            f'QLabel {{ {T.glass_pill_qss(dark, "ok", radius=10, pad="2px 9px")} font-size:11px; font-weight:600; }}'
        )
        self.license_badge.setStyleSheet(
            f'QLabel {{ {T.glass_pill_qss(dark, "gray", radius=10, pad="2px 9px")} font-size:11px; font-weight:600; }}'
        )
        for h_lbl, v_lbl in self._spec_labels:
            h_lbl.setStyleSheet(f'font-size:11px; color:{txt3}; font-weight:600; background:transparent;')
            v_lbl.setStyleSheet(f'font-size:11px; color:{txt}; background:transparent;')
        if self._theme_val_lbl is not None:
            self._theme_val_lbl.setText(f"{T.palette_label(T.get_palette())} · {'深色' if dark else '浅色'}")
        self._upd_head_lbl.setStyleSheet(f'font-size:13px; font-weight:600; color:{txt}; background:transparent;')
        self._upd_sub_lbl.setStyleSheet(f'font-size:11px; color:{txt3}; background:transparent;')
        dis_bg = 'rgba(255,255,255,0.05)' if dark else 'rgba(28,24,20,0.05)'
        dis_fg = 'rgba(255,255,255,0.32)' if dark else 'rgba(28,24,20,0.34)'
        chk_qss = (
            f'PrimaryPushButton {{ background:{accent};'
            f' color:{on_accent}; border:1px solid {accent};'
            f' border-radius:8px; padding:4px 14px; font-size:12px; font-weight:600; outline:none; }}'
            f'PrimaryPushButton:hover {{ background:{accent_hover}; border-color:{accent_hover}; }}'
            f'PrimaryPushButton:pressed {{ background:{accent}; border-color:{accent}; }}'
            f'PrimaryPushButton:disabled {{ background:{dis_bg}; color:{dis_fg}; border-color:{c(T.T.border)}; }}'
        )
        setCustomStyleSheet(self.check_button, chk_qss, chk_qss)
        GE.set_primary_button_icon_colors(self.check_button, on_accent, dis_fg)
        self._style_status_box(self._last_status_role)
        if self._last_link_info is not None and not self.update_link.isHidden():
            url, label = self._last_link_info
            self.update_link.setText(
                f'<a href="{escape(url, quote=True)}" '
                f'style="color:{accent}; text-decoration:none; font-weight:600; font-size:12px;">{label} ↗</a>'
            )

    def _style_status_box(self, role: str):
        self._last_status_role = role
        dark = isDarkTheme()
        fg, fill, edge = T.sem(dark, role)
        text_color = T.c(dark, T.T.text_2) if role == 'gray' else fg
        self.status_box.setStyleSheet(
            f'QFrame#aboutStatusBox {{ background:{fill}; border:1px solid {edge}; border-radius:8px; }}'
        )
        self.update_status.setStyleSheet(f'font-size:12px; color:{text_color}; background:transparent;')

    def _copy_version(self):
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(f'v{self.version}')
        self.copy_version_button.setText('✓ 已复制')
        self._copy_reset_timer.start()

    @staticmethod
    def _open_data_dir():
        try:
            import ad_filter as af
            target = af.CONFIG_PATH.parent if hasattr(af, 'CONFIG_PATH') else af.APP_DIR
        except Exception:
            target = Path.cwd()
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def _check_updates(self):
        if self._update_timer.isActive():
            return
        self.check_button.setEnabled(False)
        self._style_status_box('gray')
        self.update_status.setText('正在检查 GitHub 最新发行版…')
        self.update_link.hide()
        results = self._update_results = SimpleQueue()
        version = self.version

        def fetch():
            # 工作线程只写结果队列，关闭弹窗后也不会访问 Qt 控件。
            try:
                results.put(update_check.check_latest(version))
            except update_check.UpdateCheckError as error:
                results.put(error)
            except Exception:
                results.put(update_check.UpdateCheckError('检查更新时出现异常，请稍后重试。'))

        self._update_timer.start()
        Thread(target=fetch, daemon=True).start()

    def _show_update_result(self):
        try:
            result = self._update_results.get_nowait()
        except Empty:
            return
        self._update_timer.stop()
        self.check_button.setEnabled(True)
        dark = isDarkTheme()
        accent = T.c(dark, T.T.clay)
        if isinstance(result, update_check.UpdateCheckError):
            self._style_status_box('warn')
            self.update_status.setText(str(result))
            url, label = update_check.RELEASES_URL, '打开 GitHub 发行页'
        elif result is None:
            self._last_link_info = None
            self._style_status_box('ok')
            self.update_status.setText('当前版本无需更新。')
            self.update_link.hide()
            return
        else:
            self._style_status_box('clay')
            self.update_status.setText(
                f'发现新版 {result.version}' + ('。' if result.download_url else '，尚无 Windows EXE。'))
            url = result.download_url or result.release_url
            label = '下载 Windows EXE' if result.download_url else '查看新版发行页'
        self._last_link_info = (url, label)
        self.update_link.setText(
            f'<a href="{escape(url, quote=True)}" '
            f'style="color:{accent}; text-decoration:none; font-weight:600; font-size:12px;">{label} ↗</a>'
        )
        self.update_link.setToolTip(url)
        self.update_link.show()


class NoticeDialog(WorkbenchDialog):
    def __init__(self, parent, title, content, confirmation=True):
        super().__init__(parent)
        screen = (parent.screen() if parent else None) or self.screen() or QGuiApplication.primaryScreen()
        avail_w = screen.availableGeometry().width() if screen is not None else 1024
        dlg_w = max(320, min(540, avail_w - 40))
        content_w = max(240, dlg_w - 48)
        self.setFixedWidth(dlg_w)
        self.header_description = False
        self.viewLayout.addWidget(QLabel(title, self))
        text = QLabel(content, self)
        text.setWordWrap(True)
        text.setTextFormat(Qt.PlainText)
        text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        text.setMaximumWidth(content_w)
        text_h = max(48, text.heightForWidth(content_w) if text.hasHeightForWidth() else text.sizeHint().height())
        self.preferred_height = max(210, min(420, 175 + text_h))
        self.viewLayout.addWidget(text)
        self.viewLayout.addStretch()
        self.yesButton.setText('继续' if confirmation else '知道了')
        self.cancelButton.setVisible(confirmation)
        self._is_danger = confirmation and any(word in title for word in ('删除', '危险'))
        if not self._is_danger:
            self._enter_confirms = True
            self.yesButton.setDefault(True)
        if self._is_danger:
            self._custom_yes_style = True
        style_dialog(self)
        # style_dialog 注入字体 QSS 后按真实生效字体重测高度，消除测高偏差
        text.ensurePolished()
        text_h_real = max(48, text.heightForWidth(content_w) if text.hasHeightForWidth() else text.sizeHint().height())
        self.preferred_height = max(210, min(460, 175 + text_h_real))
        self.resize(self.width(), self.preferred_height)

    def refresh_custom_theme(self):
        if not getattr(self, '_is_danger', False):
            return
        dark = isDarkTheme()
        danger = T.c(dark, T.T.danger_solid)
        danger_hov = T.c(dark, T.T.danger_solid_hover)
        dis_bg = 'rgba(255,255,255,0.05)' if dark else 'rgba(28,24,20,0.05)'
        dis_fg = 'rgba(255,255,255,0.32)' if dark else 'rgba(28,24,20,0.34)'
        danger_qss = (
            f'PrimaryPushButton {{ background:{danger};'
            f' color:#ffffff; border:1px solid {danger};'
            f' border-radius:8px; padding:5px 16px; font-weight:600; outline:none; }}'
            f'PrimaryPushButton:hover {{ background:{danger_hov}; border-color:{danger_hov}; }}'
            f'PrimaryPushButton:pressed {{ background:{danger}; border-color:{danger}; }}'
            f'PrimaryPushButton:disabled {{ background:{dis_bg}; color:{dis_fg}; border-color:{T.c(dark, T.T.border)}; }}'
        )
        setCustomStyleSheet(self.yesButton, danger_qss, danger_qss)
        GE.set_primary_button_icon_colors(self.yesButton, '#ffffff', dis_fg)
