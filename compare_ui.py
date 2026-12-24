# -*- coding: utf-8 -*-
"""Apple 液态玻璃多文件夹图片画质与内容对比窗口。

提供：
- 顶部待对比目录管理（支持拖放多个文件夹、从主工作台导入、匹配精度与全量精算/快速抽样模式）
- 醒目的结论报告与风险预警卡片
- 三视图切换：综合对比与保留决策 / 逐图画质 PK（并排同步缩放平移看细节）/ 独有与异常图核查（支持一键补全复制）
- 底部保留决策固定操作栏（HTML/Markdown/CSV 报告导出、隔离/回收站/删除处置闭环）
"""
from __future__ import annotations

import os
import queue
import subprocess
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, QUrl
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    CaptionLabel,
    CheckBox,
    ComboBox,
    FluentIcon as FIF,
    PrimaryPushButton,
    ProgressBar,
    PushButton,
    SearchLineEdit,
    SubtitleLabel,
    TableWidget,
    TransparentPushButton,
    isDarkTheme,
    setCustomStyleSheet,
)

import ad_filter as af
import cds_tokens as CDST
from cds_tokens import T as CDSTT
from dialog_ui import WorkbenchDialog, _GlassCardFrame, refresh_dialog_theme, style_dialog
import folder_compare as fc
import glass_engine as GE


_TAG_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_TAG_COLORS = (
    "#C85A34", "#2563B8", "#1E8454", "#8B5CF6", "#D97706", "#0D9488", "#E11D48", "#4F46E5",
)


def _folder_tag(idx: int) -> str:
    return _TAG_LETTERS[idx] if 0 <= idx < len(_TAG_LETTERS) else f"#{idx + 1}"


def _folder_color(idx: int) -> str:
    return _TAG_COLORS[idx % len(_TAG_COLORS)]


def _fmt_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1048576:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1073741824:
        return f"{num_bytes / 1048576:.2f} MB"
    return f"{num_bytes / 1073741824:.2f} GB"


def _reveal_path(path_str: str):
    p = Path(path_str)
    if p.exists():
        if os.name == "nt" and p.is_file():
            norm_p = os.path.normpath(str(p))
            if not any(ch in norm_p for ch in ('"', "\n", "\r")):
                try:
                    subprocess.Popen(f'explorer.exe /select,"{norm_p}"')
                    return
                except Exception:
                    pass
        target = p if p.is_dir() else p.parent
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))


class _CompareViewTabs(QWidget):
    """顶部三标签玻璃胶囊切换条。"""

    def __init__(self, labels: list[str], on_change, parent=None):
        super().__init__(parent)
        self._labels = labels
        self._on_change = on_change
        self._current = 0
        self.setFixedHeight(34)
        self.buttons: list[QPushButton] = []
        lay = QHBoxLayout(self)
        lay.setContentsMargins(3, 3, 3, 3)
        lay.setSpacing(3)
        for i, lbl in enumerate(labels):
            b = QPushButton(lbl, self)
            b.setCheckable(True)
            b.setFixedHeight(28)
            b.setFocusPolicy(Qt.NoFocus)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, idx=i: self.set_index(idx))
            lay.addWidget(b)
            self.buttons.append(b)
        self.refresh_theme()

    def set_label(self, index: int, text: str):
        if 0 <= index < len(self.buttons):
            self.buttons[index].setText(text)

    def set_index(self, index: int, *, emit: bool = True):
        if not (0 <= index < len(self.buttons)):
            return
        self._current = index
        self.refresh_theme()
        if emit and callable(self._on_change):
            self._on_change(index)

    def current_index(self) -> int:
        return self._current

    def paintEvent(self, _event):
        dark = isDarkTheme()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rf = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(GE.parse_color(CDST.c(dark, CDSTT.border_soft)), 1.0))
        p.setBrush(GE.parse_color(CDST.c(dark, CDSTT.seg_track)))
        p.drawRoundedRect(rf, 9.0, 9.0)

    def refresh_theme(self):
        dark = isDarkTheme()
        accent = CDST.c(dark, CDSTT.clay)
        txt = CDST.c(dark, CDSTT.text)
        txt2 = CDST.c(dark, CDSTT.text_2)
        pill = CDST.c(dark, CDSTT.seg_pill)
        bdr = CDST.c(dark, CDSTT.border)
        hov = CDST.c(dark, CDSTT.hover)
        for i, b in enumerate(self.buttons):
            active = (i == self._current)
            b.setChecked(active)
            if active:
                b.setStyleSheet(
                    f"QPushButton {{ background:{pill}; color:{accent}; border:1px solid {bdr};"
                    f" border-radius:6px; padding:0 12px; font-size:12px; font-weight:600; outline:none; }}"
                )
            else:
                b.setStyleSheet(
                    f"QPushButton {{ background:transparent; color:{txt2}; border:none;"
                    f" border-radius:6px; padding:0 12px; font-size:12px; font-weight:400; outline:none; }}"
                    f"QPushButton:hover {{ background:{hov}; color:{txt}; }}"
                )
        self.update()


class _SingleSyncPane(QWidget):
    """并排对比中的单侧画布，支持滚轮缩放与拖拽平移并广播归一化视图状态。"""

    def __init__(self, side: str, canvas: "SyncCompareCanvas", parent=None):
        super().__init__(parent)
        self._side = side
        self._canvas = canvas
        self._pix: QPixmap | None = None
        self._error = ""
        self._loading = False
        self._title = ""
        self._badge = ""
        self._meta = ""
        self._is_winner = False
        self._is_upscale = False
        self._drag_start: QPointF | None = None
        self._pan0 = (0.5, 0.5)
        self.setMouseTracking(True)
        self.setMinimumSize(180, 160)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def set_info(self, title: str, badge: str, meta: str, is_winner: bool, is_upscale: bool):
        self._title = title
        self._badge = badge
        self._meta = meta
        self._is_winner = is_winner
        self._is_upscale = is_upscale
        self.update()

    def set_loading(self, loading: bool):
        self._loading = loading
        if loading:
            self._error = ""
        self.update()

    def set_pixmap(self, pix: QPixmap | None, error: str = ""):
        self._loading = False
        self._pix = pix
        self._error = error
        self.update()

    def paintEvent(self, _event):
        dark = isDarkTheme()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        rf = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        bg = GE.parse_color(CDST.c(dark, CDSTT.surface3))
        bdr = GE.parse_color(CDST.c(dark, CDSTT.ok if self._is_winner else CDSTT.border))
        p.setBrush(bg)
        p.setPen(QPen(bdr, 1.5 if self._is_winner else 1.0))
        p.drawRoundedRect(rf, 10.0, 10.0)

        img_rect = rf.adjusted(6, 30, -6, -42)
        if self._pix is not None and not self._pix.isNull() and img_rect.width() > 8 and img_rect.height() > 8:
            iw, ih = float(self._pix.width()), float(self._pix.height())
            fit_scale = min(img_rect.width() / max(1.0, iw), img_rect.height() / max(1.0, ih))
            zoom = self._canvas.zoom
            dw = iw * fit_scale * zoom
            dh = ih * fit_scale * zoom
            cx_n, cy_n = self._canvas.center_norm
            # 以归一化中心 (0..1) 映射，使不同分辨率的同内容图片精确对齐在同一局部细节！
            draw_x = img_rect.center().x() - dw * cx_n
            draw_y = img_rect.center().y() - dh * cy_n
            p.save()
            p.setClipRect(img_rect)
            p.drawPixmap(QRectF(draw_x, draw_y, dw, dh), self._pix, QRectF(self._pix.rect()))
            if zoom > 1.01:
                z_txt = f"{zoom * 100:.0f}% · 双击复位"
                fz = QFont("Microsoft YaHei UI")
                fz.setPixelSize(10)
                fmz = QFontMetrics(fz)
                zw = fmz.horizontalAdvance(z_txt) + 14
                zr = QRectF(img_rect.right() - zw - 8, img_rect.bottom() - 26, zw, 20)
                p.setBrush(QColor(18, 20, 24, 185))
                p.setPen(QPen(QColor(255, 255, 255, 64), 1.0))
                p.drawRoundedRect(zr, 10.0, 10.0)
                p.setFont(fz)
                p.setPen(QColor("#f5f5f5"))
                p.drawText(zr, Qt.AlignCenter, z_txt)
            p.restore()
        else:
            p.setPen(GE.parse_color(CDST.c(dark, CDSTT.text_3)))
            f = QFont("Microsoft YaHei UI")
            f.setPixelSize(12)
            p.setFont(f)
            msg = "正在加载高清原图…" if self._loading else (f"加载失败：{self._error}" if self._error else "暂无预览")
            p.drawText(img_rect, Qt.AlignCenter | Qt.TextWordWrap, msg)

        # 顶部标签栏
        f_top = QFont("Microsoft YaHei UI")
        f_top.setPixelSize(12)
        f_top.setBold(True)
        p.setFont(f_top)
        p.setPen(GE.parse_color(CDST.c(dark, CDSTT.text)))
        fm = QFontMetrics(f_top)
        title_w = max(40, int(rf.width()) - 110)
        p.drawText(QRectF(rf.left() + 10, rf.top() + 5, title_w, 22),
                   Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(self._title, Qt.ElideMiddle, title_w))
        if self._badge:
            badge_role = "warn" if self._is_upscale else ("ok" if self._is_winner else "gray")
            fg_b, fill_b, edge_b = CDST.sem(dark, badge_role)
            fb = QFont("Microsoft YaHei UI")
            fb.setPixelSize(10)
            fb.setBold(True)
            fmb = QFontMetrics(fb)
            bw = fmb.horizontalAdvance(self._badge) + 14
            br = QRectF(rf.right() - bw - 8, rf.top() + 6, bw, 20)
            p.setBrush(GE.parse_color(fill_b))
            p.setPen(QPen(GE.parse_color(edge_b), 1.0))
            p.drawRoundedRect(br, 10.0, 10.0)
            p.setFont(fb)
            p.setPen(GE.parse_color(fg_b))
            p.drawText(br, Qt.AlignCenter, self._badge)

        # 底部指标栏
        f_meta = QFont("Microsoft YaHei UI")
        f_meta.setPixelSize(11)
        p.setFont(f_meta)
        p.setPen(GE.parse_color(CDST.c(dark, CDSTT.text_2)))
        meta_rect = QRectF(rf.left() + 10, rf.bottom() - 36, rf.width() - 20, 30)
        p.drawText(meta_rect, Qt.AlignLeft | Qt.AlignVCenter | Qt.TextWordWrap, self._meta)

    def _img_draw_metrics(self, zoom: float | None = None):
        img_rect = QRectF(self.rect()).adjusted(6, 30, -6, -42)
        if self._pix is None or self._pix.isNull() or img_rect.width() <= 8 or img_rect.height() <= 8:
            return img_rect, 0.0, 0.0
        z = self._canvas.zoom if zoom is None else zoom
        iw, ih = float(self._pix.width()), float(self._pix.height())
        fit_scale = min(img_rect.width() / max(1.0, iw), img_rect.height() / max(1.0, ih))
        return img_rect, iw * fit_scale * z, ih * fit_scale * z

    def _clamp_center(self, nx: float, ny: float, zoom: float | None = None) -> tuple[float, float]:
        img_rect, dw, dh = self._img_draw_metrics(zoom)
        if dw <= img_rect.width() + 0.5:
            cx = 0.5
        else:
            half_x = (img_rect.width() * 0.5) / dw
            cx = max(half_x, min(1.0 - half_x, nx))
        if dh <= img_rect.height() + 0.5:
            cy = 0.5
        else:
            half_y = (img_rect.height() * 0.5) / dh
            cy = max(half_y, min(1.0 - half_y, ny))
        return cx, cy

    def wheelEvent(self, event):
        if self._pix is None:
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = 1.25 if delta > 0 else (1.0 / 1.25)
        img_rect, dw, dh = self._img_draw_metrics()
        anchor_rel = None
        if dw > 1.0 and dh > 1.0 and img_rect.contains(event.position()):
            cx_n, cy_n = self._canvas.center_norm
            draw_x = img_rect.center().x() - dw * cx_n
            draw_y = img_rect.center().y() - dh * cy_n
            px, py = event.position().x(), event.position().y()
            anchor_u = (px - draw_x) / dw
            anchor_v = (py - draw_y) / dh
            off_x = (img_rect.center().x() - px) / img_rect.width()
            off_y = (img_rect.center().y() - py) / img_rect.height()
            anchor_rel = (anchor_u, anchor_v, off_x, off_y, img_rect.width(), img_rect.height(), dw / self._canvas.zoom, dh / self._canvas.zoom)
        self._canvas.adjust_zoom(factor, anchor_rel=anchor_rel)
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self._pix is not None and self._canvas.zoom > 1.02:
            self._drag_start = event.position()
            self._pan0 = self._canvas.center_norm
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_start is not None and (event.buttons() & Qt.LeftButton) and self._pix is not None:
            _, dw, dh = self._img_draw_metrics()
            dw = max(1.0, dw)
            dh = max(1.0, dh)
            d = event.position() - self._drag_start
            nx, ny = self._clamp_center(self._pan0[0] - d.x() / dw, self._pan0[1] - d.y() / dh)
            self._canvas.set_center_norm(nx, ny)
            event.accept()
            return
        if self._pix is not None and self._canvas.zoom > 1.02:
            self.setCursor(Qt.OpenHandCursor)
        else:
            self.setCursor(Qt.ArrowCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_start = None
        if self._pix is not None and self._canvas.zoom > 1.02:
            self.setCursor(Qt.OpenHandCursor)
        else:
            self.setCursor(Qt.ArrowCursor)
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, _event):
        if self._canvas.zoom > 1.1:
            self._canvas.set_zoom(1.0)
        else:
            self._canvas.set_zoom(2.0)

    def contextMenuEvent(self, event):
        path_str = self._canvas._left_path if self._side == "left" else self._canvas._right_path
        menu = QMenu(self)
        menu.setStyleSheet(GE.glass_menu_qss(isDarkTheme()))
        if path_str:
            act_open = menu.addAction("打开原图", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(path_str)) if Path(path_str).exists() else None)
            act_reveal = menu.addAction("在资源管理器中定位", lambda: _reveal_path(path_str))
            if not Path(path_str).exists():
                act_open.setEnabled(False)
                act_reveal.setEnabled(False)
            menu.addSeparator()
        menu.addAction("复位缩放 (100%)", lambda: self._canvas.set_zoom(1.0))
        menu.addAction("放大至 2x", lambda: self._canvas.set_zoom(2.0))
        menu.addAction("放大至 4x", lambda: self._canvas.set_zoom(4.0))
        menu.exec(event.globalPos())


class SyncCompareCanvas(QWidget):
    """左右并排高清同步缩放看图画布（有界 2 线程解码池 + LRU 缓存 + 相邻组预加载）。"""

    _CACHE_MAX = 32

    def __init__(self, parent=None):
        super().__init__(parent)
        self.zoom = 1.0
        self.center_norm = (0.5, 0.5)
        self._left_path = ""
        self._right_path = ""
        self._req_gen = 0
        self._result_q: queue.Queue = queue.Queue()
        self._pix_cache: "OrderedDict[str, QPixmap]" = OrderedDict()
        self._inflight: set[str] = set()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._hi_q: deque = deque()
        self._lo_q: deque = deque()
        self._stopped = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(4)
        bar.addWidget(CaptionLabel("左", self))
        self.cb_left = ComboBox(self)
        self.cb_left.setMinimumWidth(105)
        self.cb_left.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        bar.addWidget(self.cb_left, 1)
        bar.addWidget(CaptionLabel("右", self))
        self.cb_right = ComboBox(self)
        self.cb_right.setMinimumWidth(105)
        self.cb_right.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        bar.addWidget(self.cb_right, 1)
        bar.addStretch(1)
        self.lbl_zoom = CaptionLabel("100%", self)
        bar.addWidget(self.lbl_zoom)
        for txt, z in (("适配", 1.0), ("2x", 2.0), ("4x", 4.0)):
            b = PushButton(txt, self)
            b.setFixedHeight(26)
            b.setMinimumWidth(36 if txt != "适配" else 44)
            b.setFocusPolicy(Qt.NoFocus)
            b.clicked.connect(lambda _=False, val=z: self.set_zoom(val))
            bar.addWidget(b)
        lay.addLayout(bar)

        panes = QHBoxLayout()
        panes.setSpacing(8)
        self.pane_left = _SingleSyncPane("left", self, self)
        self.pane_right = _SingleSyncPane("right", self, self)
        panes.addWidget(self.pane_left, 1)
        panes.addWidget(self.pane_right, 1)
        lay.addLayout(panes, 1)

        self._workers = [threading.Thread(target=self._worker_loop, daemon=True) for _ in range(2)]
        for t in self._workers:
            t.start()

        self._poll = QTimer(self)
        self._poll.setInterval(35)
        self._poll.timeout.connect(self._drain_loaded)
        self._poll.start()

    def _worker_loop(self):
        while True:
            with self._cond:
                while not self._hi_q and not self._lo_q and not self._stopped:
                    self._cond.wait(timeout=0.5)
                if self._stopped:
                    return
                if self._hi_q:
                    gen, side, p_str, is_prefetch = self._hi_q.pop()
                elif self._lo_q:
                    gen, side, p_str, is_prefetch = self._lo_q.popleft()
                else:
                    continue
                if not is_prefetch and gen != self._req_gen:
                    self._inflight.discard(p_str)
                    continue
            try:
                im, _ = af.load_display_image(Path(p_str), 2000)
                buf = im.tobytes()
                self._result_q.put((gen, side, p_str, buf, im.width, im.height, "", is_prefetch))
            except Exception as exc:
                self._result_q.put((gen, side, p_str, None, 0, 0, str(exc), is_prefetch))

    def stop(self):
        with self._cond:
            self._stopped = True
            self._hi_q.clear()
            self._lo_q.clear()
            self._inflight.clear()
            self._cond.notify_all()
        self._pix_cache.clear()
        self._poll.stop()

    def set_zoom(self, value: float, *, center: tuple[float, float] | None = None):
        self.zoom = max(1.0, min(6.0, float(value)))
        if self.zoom <= 1.01:
            self.center_norm = (0.5, 0.5)
        elif center is not None:
            nx, ny = center
            self.center_norm = self.pane_left._clamp_center(nx, ny, self.zoom) if self.pane_left._pix is not None else (
                self.pane_right._clamp_center(nx, ny, self.zoom) if self.pane_right._pix is not None else (
                    max(0.0, min(1.0, nx)), max(0.0, min(1.0, ny))
                )
            )
        else:
            nx, ny = self.center_norm
            self.center_norm = self.pane_left._clamp_center(nx, ny, self.zoom) if self.pane_left._pix is not None else self.center_norm
        self.lbl_zoom.setText("100%" if self.zoom <= 1.01 else f"{self.zoom * 100:.0f}%")
        self.pane_left.update()
        self.pane_right.update()

    def adjust_zoom(self, factor: float, *, anchor_rel=None):
        new_z = max(1.0, min(6.0, self.zoom * float(factor)))
        center = None
        if anchor_rel is not None and new_z > 1.01:
            au, av, off_x, off_y, rw, rh, base_w, base_h = anchor_rel
            new_dw = max(1.0, base_w * new_z)
            new_dh = max(1.0, base_h * new_z)
            center = ((off_x * rw) / new_dw + au, (off_y * rh) / new_dh + av)
        self.set_zoom(new_z, center=center)

    def set_center_norm(self, nx: float, ny: float):
        self.center_norm = (nx, ny)
        self.pane_left.update()
        self.pane_right.update()

    def _put_cache(self, path: str, pix: QPixmap):
        self._pix_cache[path] = pix
        self._pix_cache.move_to_end(path)
        while len(self._pix_cache) > self._CACHE_MAX:
            self._pix_cache.popitem(last=False)

    def preload_paths(self, paths: list[str]):
        if self._stopped or not paths:
            return
        with self._cond:
            for p_str in paths:
                if not p_str or p_str in self._pix_cache or p_str in self._inflight:
                    continue
                if len(self._lo_q) >= 8:
                    _, _, old_p, _ = self._lo_q.popleft()
                    self._inflight.discard(old_p)
                self._inflight.add(p_str)
                self._lo_q.append((0, "", p_str, True))
                self._cond.notify()

    def load_pair(self, left_path: str, right_path: str):
        self._left_path = left_path
        self._right_path = right_path
        with self._cond:
            self._req_gen += 1
            gen = self._req_gen
            self._hi_q.clear()
        self.set_zoom(1.0)

        for side, p_str, pane in (("left", left_path, self.pane_left), ("right", right_path, self.pane_right)):
            if not p_str:
                pane.set_pixmap(None, "该文件夹无此图片")
                continue
            cached = self._pix_cache.get(p_str)
            if cached is not None and not cached.isNull():
                self._pix_cache.move_to_end(p_str)
                pane.set_pixmap(cached)
                continue
            pane.set_loading(True)
            with self._cond:
                self._inflight.add(p_str)
                self._hi_q.append((gen, side, p_str, False))
                self._cond.notify()

    def _drain_loaded(self):
        while True:
            try:
                gen, side, p_str, buf, w, h, err, is_prefetch = self._result_q.get_nowait()
            except queue.Empty:
                break
            with self._lock:
                self._inflight.discard(p_str)
            if self._stopped:
                continue
            pix = None
            if buf is not None:
                qimg = QImage(buf, w, h, w * 3, QImage.Format_RGB888).copy()
                pix = QPixmap.fromImage(qimg)
                if not pix.isNull():
                    self._put_cache(p_str, pix)
            if is_prefetch:
                # 预取期间如果当前正在等待同一路径，也直接更新上屏
                if pix is not None:
                    if p_str == self._left_path and self.pane_left._loading:
                        self.pane_left.set_pixmap(pix)
                    if p_str == self._right_path and self.pane_right._loading:
                        self.pane_right.set_pixmap(pix)
                continue
            if gen != self._req_gen:
                continue
            if p_str == self._left_path:
                self.pane_left.set_pixmap(pix, err if pix is None else "")
            if p_str == self._right_path:
                self.pane_right.set_pixmap(pix, err if pix is None else "")


class FolderCompareDialog(WorkbenchDialog):
    """多文件夹图片画质与内容对比窗口（Apple 液态玻璃风格）。"""

    def __init__(self, app, initial_dirs: list[str] | None = None):
        super().__init__(app)
        self.app = app
        self.resizable = True
        self.preferred_height = 780
        self.setAcceptDrops(True)
        self.widget.setFixedWidth(1160)

        self._folders: list[str] = []
        self._report: fc.CompareReport | None = None
        self._keep_checks: dict[int, CheckBox] = {}
        self._event_q: queue.Queue = queue.Queue()
        self._cancel = threading.Event()
        self._running = False
        self._run_gen = 0
        self._disposing = False
        self._chip_remove_btns: list[QPushButton] = []
        self._pk_filtered: list[fc.MatchedGroup] = []
        self._unique_rows: list[tuple[str, object]] = []
        self._pk_pair_indices: tuple[int, int] = (0, 1)
        self._syncing_pair_combo = False

        self.viewLayout.setContentsMargins(18, 10, 18, 8)
        self.viewLayout.setSpacing(7)
        self.viewLayout.addWidget(SubtitleLabel("文件夹画质与内容对比", self.widget))
        tip = CaptionLabel("选择 2 个或多个同内容不同画质的图片文件夹（如写真原画/压缩版、漫画不同图源），自动生成客观对比报告并安全选择保留。", self.widget)
        tip.setWordWrap(True)
        self.viewLayout.addWidget(tip)

        # ---- 1. 待对比目录与参数玻璃卡片 ----
        cfg_card = _GlassCardFrame(self, radius=12.0, elevated=True)
        cfg_lay = QVBoxLayout(cfg_card)
        cfg_lay.setContentsMargins(12, 7, 12, 7)
        cfg_lay.setSpacing(5)

        self._chips_host = QWidget(cfg_card)
        self._chips_lay = QHBoxLayout(self._chips_host)
        self._chips_lay.setContentsMargins(0, 0, 0, 0)
        self._chips_lay.setSpacing(6)
        self._chips_scroll = QScrollArea(cfg_card)
        self._chips_scroll.setWidgetResizable(True)
        self._chips_scroll.setFrameShape(QScrollArea.NoFrame)
        self._chips_scroll.setFixedHeight(32)
        self._chips_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._chips_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._chips_scroll.setWidget(self._chips_host)
        cfg_lay.addWidget(self._chips_scroll)

        dir_row = QHBoxLayout()
        dir_row.setSpacing(8)
        self.btn_add_dir = PushButton(FIF.FOLDER_ADD, "添加文件夹", cfg_card)
        self.btn_add_dir.setFixedHeight(30)
        self.btn_add_dir.setFocusPolicy(Qt.NoFocus)
        self.btn_add_dir.clicked.connect(self._add_dir_dialog)
        self.btn_from_main = PushButton("导入工作台目录", cfg_card)
        self.btn_from_main.setFixedHeight(30)
        self.btn_from_main.setFocusPolicy(Qt.NoFocus)
        self.btn_from_main.clicked.connect(self._import_main_roots)
        self.btn_clear_dirs = PushButton("清空", cfg_card)
        self.btn_clear_dirs.setFixedHeight(30)
        self.btn_clear_dirs.setFocusPolicy(Qt.NoFocus)
        self.btn_clear_dirs.clicked.connect(self._clear_dirs)
        for b in (self.btn_add_dir, self.btn_from_main, self.btn_clear_dirs):
            dir_row.addWidget(b)
        dir_row.addStretch(1)

        self.btn_cancel_run = PushButton("取消", cfg_card)
        self.btn_cancel_run.setFixedHeight(30)
        self.btn_cancel_run.setFocusPolicy(Qt.NoFocus)
        self.btn_cancel_run.clicked.connect(self._cancel_compare)
        self.btn_cancel_run.hide()
        self.btn_run = PrimaryPushButton(FIF.PLAY, "开始对比", cfg_card)
        self.btn_run.setFixedHeight(30)
        self.btn_run.setMinimumWidth(100)
        self.btn_run.setFocusPolicy(Qt.NoFocus)
        self.btn_run.clicked.connect(self.start_compare)
        dir_row.addWidget(self.btn_cancel_run)
        dir_row.addWidget(self.btn_run)
        cfg_lay.addLayout(dir_row)

        opt_row = QHBoxLayout()
        opt_row.setSpacing(8)
        opt_row.addWidget(CaptionLabel("匹配精度", cfg_card))
        self.cb_sens = ComboBox(cfg_card)
        self.cb_sens.addItems(["标准推荐", "精准严格", "宽松容错"])
        self.cb_sens.setFixedHeight(30)
        self.cb_sens.setMinimumWidth(100)
        opt_row.addWidget(self.cb_sens)

        opt_row.addWidget(CaptionLabel("评估模式", cfg_card))
        self.cb_mode = ComboBox(cfg_card)
        self.cb_mode.addItems(["全量精算（严谨）", "超大集抽样（快）"])
        self.cb_mode.setFixedHeight(30)
        self.cb_mode.setMinimumWidth(134)
        opt_row.addWidget(self.cb_mode)

        self.cb_ads = CheckBox("统计疑似广告", cfg_card)
        self.cb_ads.setChecked(True)
        self.cb_qr_ads = CheckBox("含二维码", cfg_card)
        self.cb_qr_ads.setChecked(False)
        self.cb_qr_ads.setToolTip("统计疑似广告时同时解码二维码链接（更全面但略慢）")
        self.cb_ads.stateChanged.connect(lambda _=0: self.cb_qr_ads.setEnabled(self.cb_ads.isChecked()))
        opt_row.addWidget(self.cb_ads)
        opt_row.addWidget(self.cb_qr_ads)
        opt_row.addStretch(1)
        cfg_lay.addLayout(opt_row)

        # 进度条
        self.prog_wrap = QWidget(cfg_card)
        pl = QHBoxLayout(self.prog_wrap)
        pl.setContentsMargins(0, 2, 0, 0)
        pl.setSpacing(10)
        self.lbl_prog = CaptionLabel("准备就绪", self.prog_wrap)
        self.prog_bar = ProgressBar(self.prog_wrap)
        self.prog_bar.setFixedHeight(6)
        pl.addWidget(self.lbl_prog)
        pl.addWidget(self.prog_bar, 1)
        self.prog_wrap.hide()
        cfg_lay.addWidget(self.prog_wrap)
        self.viewLayout.addWidget(cfg_card)

        # ---- 2. 结论报告高亮卡片 ----
        self.summary_card = _GlassCardFrame(self, radius=12.0, elevated=True)
        self._summary_accent_bar = QFrame(self.summary_card)
        self._summary_accent_bar.setFixedWidth(4)
        self._summary_accent_bar.setStyleSheet("background:transparent;border-radius:2px;")
        sum_outer = QHBoxLayout(self.summary_card)
        sum_outer.setContentsMargins(10, 8, 14, 8)
        sum_outer.setSpacing(10)
        sum_outer.addWidget(self._summary_accent_bar)
        sl = QVBoxLayout()
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(4)
        sum_outer.addLayout(sl, 1)
        head_row = QHBoxLayout()
        head_row.setSpacing(8)
        self.lbl_headline = QLabel("添加至少 2 个文件夹后点击「开始对比」", self.summary_card)
        self.lbl_headline.setStyleSheet("font-size:15px;font-weight:700;")
        self.lbl_headline.setWordWrap(True)
        self.lbl_headline.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        head_row.addWidget(self.lbl_headline, 1)
        self.lbl_conf_badge = QLabel("", self.summary_card)
        self.lbl_conf_badge.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.lbl_conf_badge.hide()
        head_row.addWidget(self.lbl_conf_badge)
        sl.addLayout(head_row)
        self.lbl_summary_detail = CaptionLabel("引擎将进行多重指纹匹配、对齐尺度清晰度评估、假高清放大取证及缺页/广告污染检测。", self.summary_card)
        self.lbl_summary_detail.setWordWrap(True)
        self.lbl_summary_detail.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        sl.addWidget(self.lbl_summary_detail)
        self.warn_container = QWidget(self.summary_card)
        self.warn_lay = QVBoxLayout(self.warn_container)
        self.warn_lay.setContentsMargins(0, 2, 0, 0)
        self.warn_lay.setSpacing(4)
        self.warn_container.hide()
        sl.addWidget(self.warn_container)
        self.viewLayout.addWidget(self.summary_card)

        # ---- 3. 三标签内容区 ----
        self.tabs = _CompareViewTabs(
            ["综合对比与保留决策", "逐图画质 PK (0)", "独有 / 异常图 (0)"],
            self._switch_tab,
            self,
        )
        self.viewLayout.addWidget(self.tabs, 0, Qt.AlignLeft)
        self.stack = QStackedWidget(self)
        self.stack.addWidget(self._build_overview_page())
        self.stack.addWidget(self._build_pk_page())
        self.stack.addWidget(self._build_unique_page())
        self.viewLayout.addWidget(self.stack, 1)

        # ---- 4. 底部决策栏（独立停靠于滚动内容区下方、弹窗页脚上方）----
        self.decision_bar = QFrame(self)
        self.decision_bar.setObjectName("compareDecisionBar")
        self.footer_bar_inner = QHBoxLayout(self.decision_bar)
        self.footer_bar_inner.setContentsMargins(20, 8, 20, 8)
        self.footer_bar_inner.setSpacing(8)
        self.lbl_decision = CaptionLabel("尚未生成对比报告", self.decision_bar)
        self.lbl_decision.setWordWrap(True)
        self.lbl_decision.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.footer_bar_inner.addWidget(self.lbl_decision, 1)

        self.btn_export_rep = PushButton(FIF.SAVE, "导出报告", self.decision_bar)
        self.btn_export_rep.setFixedHeight(32)
        self.btn_export_rep.setEnabled(False)
        self.btn_export_rep.setFocusPolicy(Qt.NoFocus)
        self.btn_export_rep.clicked.connect(self._open_export_menu)
        self.footer_bar_inner.addWidget(self.btn_export_rep)

        self.footer_bar_inner.addWidget(CaptionLabel("淘汰处置", self.decision_bar))
        self.cb_dispose_mode = ComboBox(self.decision_bar)
        self.cb_dispose_mode.addItems(["隔离（可恢复）", "系统回收站", "永久删除"])
        self.cb_dispose_mode.setFixedHeight(32)
        self.cb_dispose_mode.setMinimumWidth(126)
        self.cb_dispose_mode.currentIndexChanged.connect(lambda _=0: self._update_decision_bar())
        self.footer_bar_inner.addWidget(self.cb_dispose_mode)

        self.btn_execute = PrimaryPushButton(FIF.DELETE, "执行保留决策", self.decision_bar)
        self.btn_execute.setFixedHeight(32)
        self.btn_execute.setMinimumWidth(116)
        self.btn_execute.setEnabled(False)
        self.btn_execute.setFocusPolicy(Qt.NoFocus)
        self.btn_execute.clicked.connect(self._execute_decision)
        self.footer_bar_inner.addWidget(self.btn_execute)

        self.yesButton.hide()
        self.cancelButton.setText("关闭")
        style_dialog(self)
        # style_dialog 后将决策栏固定插入 content_scroll 与 footer 之间，避免随表格滚动或被裁切
        self.vBoxLayout.insertWidget(self.vBoxLayout.indexOf(self.footer), self.decision_bar)
        refresh_dialog_theme(self)

        # 页头补加最大化/还原按钮
        header = self.findChild(QFrame, "dialogHeader")
        if header is not None and header.layout() is not None:
            self.maxButton = QPushButton("☐", header)
            self.maxButton.setObjectName("dialogClose")
            self.maxButton.setToolTip("最大化 / 还原")
            self.maxButton.setCursor(Qt.PointingHandCursor)
            self.maxButton.setFixedSize(32, 32)
            self.maxButton.clicked.connect(self._toggle_maximize)
            header.layout().insertWidget(header.layout().count() - 1, self.maxButton, 0, Qt.AlignTop)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(80)
        self._poll_timer.timeout.connect(self._poll_events)
        self._poll_timer.start()

        if initial_dirs:
            self.add_folders(initial_dirs)
        else:
            self._rebuild_chips()

        self.refresh_custom_theme()

    def _toggle_maximize(self):
        if self.isMaximized():
            self.showNormal()
            self.maxButton.setText("☐")
        else:
            self.showMaximized()
            self.maxButton.setText("❐")

    def _build_overview_page(self) -> QWidget:
        page = QWidget(self)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 4, 0, 0)
        lay.setSpacing(8)
        t = TableWidget(page)
        t.setColumnCount(12)
        t.setHorizontalHeaderLabels([
            "保留", "排名", "文件夹", "综合分", "有效/损坏", "总体积",
            "中位分辨率", "清晰度", "纯净度", "胜/平/负(胜率)", "独有", "标注",
        ])
        t.verticalHeader().hide()
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.SingleSelection)
        t.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        t.setWordWrap(False)
        t.horizontalHeader().setStretchLastSection(False)
        t.horizontalHeader().setMinimumSectionSize(44)
        for col, w in (
            (0, 52), (1, 72), (2, 160), (3, 68), (4, 76), (5, 96),
            (6, 96), (7, 68), (8, 68), (9, 122), (10, 56), (11, 160),
        ):
            t.horizontalHeader().setSectionResizeMode(col, QHeaderView.Interactive)
            t.setColumnWidth(col, w)
        t.setMinimumHeight(124)
        t.itemSelectionChanged.connect(self._refresh_folder_detail_card)
        t.cellDoubleClicked.connect(self._open_overview_folder)
        self.overview_table = t
        lay.addWidget(t, 1)

        # 选中文件夹的四维分项详情卡片
        detail_card = _GlassCardFrame(page, radius=11.0)
        dl = QVBoxLayout(detail_card)
        dl.setContentsMargins(14, 10, 14, 10)
        dl.setSpacing(6)
        top_r = QHBoxLayout()
        self.lbl_ov_title = QLabel("在上方表格选中任意文件夹查看四维评分明细与分位数", detail_card)
        self.lbl_ov_title.setStyleSheet("font-size:13px;font-weight:600;")
        self.lbl_ov_title.setWordWrap(True)
        self.lbl_ov_title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        top_r.addWidget(self.lbl_ov_title, 1)
        self.btn_ov_open = PushButton(FIF.FOLDER, "打开目录", detail_card)
        self.btn_ov_open.setFixedHeight(28)
        self.btn_ov_open.setEnabled(False)
        self.btn_ov_open.setFocusPolicy(Qt.NoFocus)
        self.btn_ov_open.clicked.connect(lambda: self._open_overview_folder(self.overview_table.currentRow(), 0))
        top_r.addWidget(self.btn_ov_open)
        dl.addLayout(top_r)

        bars_row = QHBoxLayout()
        bars_row.setSpacing(14)
        self._dim_bars: dict[str, tuple[QLabel, QProgressBar]] = {}
        for key, label, max_v in (
            ("res", "有效分辨率", 30),
            ("sharp", "同图清晰度", 35),
            ("purity", "压缩纯净度", 15),
            ("comp", "完整与健康", 20),
        ):
            box = QVBoxLayout()
            box.setSpacing(3)
            lbl = QLabel(f"{label} — / {max_v}", detail_card)
            lbl.setStyleSheet("font-size:11px;")
            bar = QProgressBar(detail_card)
            bar.setRange(0, max_v * 10)
            bar.setValue(0)
            bar.setTextVisible(False)
            bar.setFixedHeight(6)
            box.addWidget(lbl)
            box.addWidget(bar)
            bars_row.addLayout(box, 1)
            self._dim_bars[key] = (lbl, bar)
        dl.addLayout(bars_row)

        self.lbl_ov_meta = CaptionLabel("", detail_card)
        self.lbl_ov_meta.setWordWrap(True)
        self.lbl_ov_meta.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        dl.addWidget(self.lbl_ov_meta)
        lay.addWidget(detail_card)
        return page

    def _build_pk_page(self) -> QWidget:
        page = QWidget(self)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 4, 0, 0)
        lay.setSpacing(6)
        splitter = QSplitter(Qt.Horizontal, page)
        splitter.setChildrenCollapsible(False)

        left = QWidget(splitter)
        left.setMinimumWidth(268)
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 6, 0)
        ll.setSpacing(6)
        self.cb_pk_filter = ComboBox(left)
        self.cb_pk_filter.addItems(["全部共有图组", "画质差距最大", "推荐目录未胜出", "存在异常（假放大/色差/画幅差）", "平局画面"])
        self.cb_pk_filter.setFixedHeight(30)
        self.cb_pk_filter.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.cb_pk_filter.currentIndexChanged.connect(lambda _=0: self._populate_pk_list())
        ll.addWidget(self.cb_pk_filter)

        self.pk_table = TableWidget(left)
        self.pk_table.setColumnCount(4)
        self.pk_table.setHorizontalHeaderLabels(["组", "相似度", "胜出", "分差"])
        self.pk_table.verticalHeader().hide()
        self.pk_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.pk_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.pk_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.pk_table.setMinimumWidth(274)
        self.pk_table.horizontalHeader().setMinimumSectionSize(48)
        self.pk_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.pk_table.setColumnWidth(0, 64)
        self.pk_table.setColumnWidth(1, 90)
        self.pk_table.setColumnWidth(3, 66)
        self.pk_table.itemSelectionChanged.connect(self._on_pk_selected)
        ll.addWidget(self.pk_table, 1)

        self.pk_canvas = SyncCompareCanvas(splitter)
        self.pk_canvas.cb_left.currentIndexChanged.connect(self._on_pk_combo_changed)
        self.pk_canvas.cb_right.currentIndexChanged.connect(self._on_pk_combo_changed)
        splitter.setSizes([296, 740])
        lay.addWidget(splitter, 1)
        return page

    def _build_unique_page(self) -> QWidget:
        page = QWidget(self)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 4, 0, 0)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.cb_uniq_kind = ComboBox(page)
        self.cb_uniq_kind.addItems(["独有图片", "损坏图片", "目录内重复图"])
        self.cb_uniq_kind.setFixedHeight(30)
        self.cb_uniq_kind.setMinimumWidth(130)
        self.cb_uniq_kind.currentIndexChanged.connect(lambda _=0: self._populate_unique_table())
        bar.addWidget(self.cb_uniq_kind)

        self.cb_uniq_folder = ComboBox(page)
        self.cb_uniq_folder.addItem("全部文件夹")
        self.cb_uniq_folder.setFixedHeight(30)
        self.cb_uniq_folder.setMinimumWidth(160)
        self.cb_uniq_folder.currentIndexChanged.connect(lambda _=0: self._populate_unique_table())
        bar.addWidget(self.cb_uniq_folder)

        self.uniq_search = SearchLineEdit(page)
        self.uniq_search.setPlaceholderText("搜索文件名或路径")
        self.uniq_search.setFixedHeight(30)
        self.uniq_search.setMinimumWidth(150)
        self.uniq_search.textChanged.connect(lambda _="": self._populate_unique_table())
        self.uniq_search.clearSignal.connect(lambda: self._populate_unique_table())
        bar.addWidget(self.uniq_search, 1)

        self.btn_copy_unique = PushButton(FIF.COPY, "补全复制到保留文件夹", page)
        self.btn_copy_unique.setFixedHeight(30)
        self.btn_copy_unique.setEnabled(False)
        self.btn_copy_unique.setFocusPolicy(Qt.NoFocus)
        self.btn_copy_unique.clicked.connect(self._copy_selected_unique)
        bar.addWidget(self.btn_copy_unique)
        lay.addLayout(bar)

        t = TableWidget(page)
        t.setColumnCount(6)
        t.setHorizontalHeaderLabels(["来源", "文件名", "分辨率 / 大小", "格式", "状态/说明", "完整路径"])
        t.verticalHeader().hide()
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.ExtendedSelection)
        t.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        t.setWordWrap(False)
        t.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        t.setColumnWidth(0, 120)
        t.setColumnWidth(1, 180)
        t.setColumnWidth(2, 140)
        t.setColumnWidth(3, 66)
        t.setColumnWidth(4, 150)
        t.itemSelectionChanged.connect(self._sync_copy_unique_btn)
        t.cellDoubleClicked.connect(self._open_unique_item)
        t.setContextMenuPolicy(Qt.CustomContextMenu)
        t.customContextMenuRequested.connect(self._on_unique_context_menu)
        self.unique_table = t
        lay.addWidget(t, 1)
        return page

    # ---------- 目录管理 ----------
    def dragEnterEvent(self, event):
        if not self._running and not self._disposing and af.collect_dirs(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if not self._running and not self._disposing and af.collect_dirs(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        dirs = af.collect_dirs(event.mimeData())
        if dirs and not self._running and not self._disposing:
            self.add_folders(dirs)
            event.acceptProposedAction()
        else:
            event.ignore()

    def add_folders(self, dirs: list[str]):
        seen = {os.path.normcase(af._norm_root(p)) for p in self._folders}
        added = 0
        for d in dirs:
            if not d:
                continue
            p = Path(d)
            if not p.is_dir():
                continue
            norm = af._norm_root(p)
            key = os.path.normcase(norm)
            if key not in seen:
                seen.add(key)
                self._folders.append(norm)
                added += 1
        invalidated = False
        if added and self._report is not None:
            self._report = None
            self._keep_checks.clear()
            self._clear_report_views()
            invalidated = True
            self.show_toast("对比目录已变更，请重新点击「开始对比」", "warn")
        self._rebuild_chips()
        if added and not invalidated:
            self.show_toast(f"已添加 {added} 个对比文件夹（共 {len(self._folders)} 个）", "ok")

    def _add_dir_dialog(self):
        d = QFileDialog.getExistingDirectory(self, "选择要对比的图片文件夹")
        if d:
            self.add_folders([d])

    def _import_main_roots(self):
        roots = self.app.get_roots() if hasattr(self.app, "get_roots") else []
        if not roots:
            self.show_toast("主工作台当前没有已添加的文件夹", "warn")
            return
        self.add_folders(roots)

    def _clear_dirs(self):
        if self._running or self._disposing:
            return
        self._folders.clear()
        self._report = None
        self._keep_checks.clear()
        self._rebuild_chips()
        self._clear_report_views()

    def _remove_dir(self, path_str: str):
        if self._running or self._disposing:
            return
        key = os.path.normcase(af._norm_root(path_str))
        before = len(self._folders)
        self._folders = [p for p in self._folders if os.path.normcase(af._norm_root(p)) != key]
        if len(self._folders) < before and self._report is not None:
            self._report = None
            self._keep_checks.clear()
            self._clear_report_views()
            self.show_toast("对比目录已变更，请重新点击「开始对比」", "warn")
        self._rebuild_chips()

    def _rebuild_chips(self):
        self._chip_remove_btns = []
        while self._chips_lay.count():
            item = self._chips_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        dark = isDarkTheme()
        busy = self._running or self._disposing
        if not self._folders:
            hint = CaptionLabel("将 2 个或多个待对比文件夹拖入此处，或点击下方「添加文件夹」", self._chips_host)
            self._chips_lay.addWidget(hint)
            self._chips_lay.addStretch(1)
        else:
            for i, p_str in enumerate(self._folders):
                tag = _folder_tag(i)
                col = _folder_color(i)
                chip = QFrame(self._chips_host)
                chip.setStyleSheet(
                    f"QFrame {{ background:{CDST.c(dark, CDSTT.seg_track)}; border:1px solid {CDST.c(dark, CDSTT.border)};"
                    f" border-radius:7px; }}"
                )
                cl = QHBoxLayout(chip)
                cl.setContentsMargins(8, 2, 4, 2)
                cl.setSpacing(4)
                dot = QLabel(tag, chip)
                dot.setStyleSheet(f"color:#fff;background:{col};border-radius:4px;padding:0 5px;font-size:10px;font-weight:700;border:none;")
                name_lbl = QLabel(Path(p_str).name or p_str, chip)
                name_lbl.setStyleSheet(f"color:{CDST.c(dark, CDSTT.text)};background:transparent;border:none;font-size:12px;")
                name_lbl.setToolTip(p_str)
                btn_x = QPushButton("×", chip)
                btn_x.setFixedSize(18, 18)
                btn_x.setCursor(Qt.PointingHandCursor)
                btn_x.setFocusPolicy(Qt.NoFocus)
                btn_x.setEnabled(not busy)
                btn_x.setStyleSheet(f"QPushButton {{ border:none;background:transparent;color:{CDST.c(dark, CDSTT.text_3)};font-size:13px;padding:0; }}"
                                    f"QPushButton:hover {{ color:{CDST.c(dark, CDSTT.danger)}; }}"
                                    f"QPushButton:disabled {{ color:transparent; }}")
                btn_x.clicked.connect(lambda _=False, target=p_str: self._remove_dir(target))
                self._chip_remove_btns.append(btn_x)
                cl.addWidget(dot)
                cl.addWidget(name_lbl)
                cl.addWidget(btn_x)
                self._chips_lay.addWidget(chip)
            self._chips_lay.addStretch(1)
        self.btn_run.setEnabled(len(self._folders) >= 2 and not busy)

    def _clear_report_views(self):
        self.lbl_headline.setText("添加至少 2 个文件夹后点击「开始对比」")
        self.lbl_conf_badge.hide()
        if hasattr(self, "_summary_accent_bar"):
            self._summary_accent_bar.setStyleSheet("background:transparent;border-radius:2px;")
        self.lbl_summary_detail.setText("引擎将进行多重指纹匹配、对齐尺度清晰度评估、假高清放大取证及缺页/广告污染检测。")
        self._clear_warnings()
        self.overview_table.setRowCount(0)
        self.pk_table.setRowCount(0)
        self.unique_table.setRowCount(0)
        self._pk_filtered = []
        self._unique_rows = []
        self.tabs.set_label(1, "逐图画质 PK (0)")
        self.tabs.set_label(2, "独有 / 异常图 (0)")
        self.btn_export_rep.setEnabled(False)
        self.btn_execute.setEnabled(False)
        self.lbl_decision.setText("尚未生成对比报告")
        self.lbl_ov_title.setText("在上方表格选中任意文件夹查看四维评分明细与分位数")
        self.lbl_ov_meta.setText("")
        self.btn_ov_open.setEnabled(False)
        if hasattr(self, "pk_canvas"):
            self.pk_canvas.load_pair("", "")
        for _, (lbl, bar) in getattr(self, "_dim_bars", {}).items():
            head = lbl.text().split()[0]
            lbl.setText(f"{head} — / {bar.maximum() // 10}")
            bar.setValue(0)
        if hasattr(self, "btn_copy_unique"):
            self.btn_copy_unique.setEnabled(False)

    def _clear_warnings(self):
        while self.warn_lay.count():
            it = self.warn_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self.warn_container.hide()

    # ---------- 执行对比 ----------
    def start_compare(self):
        if self._running or self._disposing:
            return
        if len(self._folders) < 2:
            self.show_toast("请至少添加 2 个不同的文件夹", "warn")
            return
        sens_map = {0: "standard", 1: "strict", 2: "loose"}
        opts = fc.CompareOptions(
            sensitivity=sens_map.get(self.cb_sens.currentIndex(), "standard"),
            quality_mode="full" if self.cb_mode.currentIndex() == 0 else "fast_sample",
            check_ads=self.cb_ads.isChecked(),
            check_qr_in_ads=bool(self.cb_ads.isChecked() and self.cb_qr_ads.isChecked()),
            workers=int(self.app.cfg.get("workers", 4)) if hasattr(self.app, "cfg") else 4,
        )
        self._running = True
        self._run_gen += 1
        run_gen = self._run_gen
        self._cancel = threading.Event()
        self._set_busy_ui(True)
        self.prog_wrap.show()
        self.prog_bar.setValue(0)
        self.lbl_prog.setText("正在准备对比任务…")
        dirs = list(self._folders)
        cfg = dict(self.app.cfg) if hasattr(self.app, "cfg") else None
        cache = getattr(self.app, "_cache", None)
        cancel_ev = self._cancel

        def _worker():
            try:
                rep = fc.compare_folders(
                    dirs,
                    cfg=cfg,
                    options=opts,
                    cache=cache,
                    progress_cb=lambda stage, d, t: self._event_q.put(("progress", (run_gen, stage, d, t))),
                    cancel=cancel_ev,
                )
                self._event_q.put(("done", (run_gen, rep)))
            except InterruptedError:
                self._event_q.put(("cancelled", (run_gen, None)))
            except Exception as exc:
                self._event_q.put(("error", (run_gen, str(exc))))

        threading.Thread(target=_worker, daemon=True).start()

    def _cancel_compare(self):
        if self._running:
            self._cancel.set()
            self.lbl_prog.setText("正在取消对比…")
            self.btn_cancel_run.setEnabled(False)

    def _set_busy_ui(self, busy: bool):
        self.btn_run.setEnabled(not busy and len(self._folders) >= 2)
        self.btn_cancel_run.setVisible(busy)
        self.btn_cancel_run.setEnabled(busy)
        for b in (self.btn_add_dir, self.btn_from_main, self.btn_clear_dirs,
                  self.cb_sens, self.cb_mode, self.cb_ads, self.cb_qr_ads,
                  self.btn_export_rep, self.btn_execute, self.cb_dispose_mode,
                  getattr(self, "uniq_search", None)):
            if b is not None:
                b.setEnabled(not busy)
        for bx in getattr(self, "_chip_remove_btns", ()):
            try:
                bx.setEnabled(not busy)
            except RuntimeError:
                pass
        if not busy:
            self.cb_qr_ads.setEnabled(self.cb_ads.isChecked())
            self.btn_export_rep.setEnabled(self._report is not None)
            self._update_decision_bar()
            self._sync_copy_unique_btn()
        else:
            self.btn_copy_unique.setEnabled(False)

    def _poll_events(self):
        while True:
            try:
                kind, payload = self._event_q.get_nowait()
            except queue.Empty:
                break
            if kind in ("progress", "done", "cancelled", "error"):
                if isinstance(payload, tuple) and len(payload) >= 2:
                    gen = payload[0]
                    if gen != self._run_gen:
                        continue
                    if kind == "progress":
                        _, stage, done, total = payload
                        pct = int(round(done * 100 / max(1, total)))
                        self.prog_bar.setValue(max(0, min(100, pct)))
                        self.lbl_prog.setText(f"{stage}（{done}/{total}）")
                        continue
                    payload = payload[1]
                else:
                    continue
            if kind == "done":
                self._running = False
                self.prog_wrap.hide()
                self._set_busy_ui(False)
                self._render_report(payload)
            elif kind == "cancelled":
                self._running = False
                self.prog_wrap.hide()
                self._set_busy_ui(False)
                self.show_toast("对比已取消", "warn")
            elif kind == "error":
                self._running = False
                self.prog_wrap.hide()
                self._set_busy_ui(False)
                self.app._info("对比失败", payload)
            elif kind == "disposed":
                self._disposing = False
                done_n, errors, ok_dirs, mode = payload[:4]
                used_qs = payload[4] if len(payload) > 4 else []
                if mode == "quarantine" and used_qs and getattr(self.app, "_quarantine_override", None) is None:
                    known = list(self.app.cfg.get("quarantine_locations", []))
                    known_keys = {os.path.normcase(af._norm_root(p)) for p in known if p}
                    changed_cfg = False
                    for q_str in used_qs:
                        qn = af._norm_root(q_str)
                        if os.path.normcase(qn) not in known_keys:
                            known.append(qn)
                            known_keys.add(os.path.normcase(qn))
                            changed_cfg = True
                    if changed_cfg:
                        self.app.cfg["quarantine_locations"] = known
                        try:
                            af.save_config(self.app.cfg)
                        except Exception:
                            pass
                self._set_busy_ui(False)
                if ok_dirs:
                    ok_keys = {os.path.normcase(af._norm_root(p)) for p in ok_dirs}
                    self._folders = [p for p in self._folders if os.path.normcase(af._norm_root(p)) not in ok_keys]
                    # 同步清理主工作台中包含已淘汰目录的扫描根与孤立结果
                    if hasattr(self.app, "_roots"):
                        removed_main = [r for r in list(self.app._roots) if os.path.normcase(af._norm_root(r)) in ok_keys]
                        if removed_main or hasattr(self.app, "_prune_removed_roots"):
                            if removed_main:
                                self.app._roots = [r for r in self.app._roots if os.path.normcase(af._norm_root(r)) not in ok_keys]
                            self.app._prune_removed_roots(ok_dirs)
                            if hasattr(self.app, "folder_bar"):
                                self.app.folder_bar.rebuild()
                            if hasattr(self.app, "refresh"):
                                self.app.refresh()
                            if hasattr(self.app, "_reload_reason_filter"):
                                self.app._reload_reason_filter()
                    self._rebuild_chips()
                    if self._report is not None:
                        self._clear_report_views()
                        self._report = None
                msg = f"已处置 {done_n} 个文件夹" + (f"，{len(errors)} 个失败" if errors else "")
                self.show_toast(msg, "ok" if not errors else "warn")
                if errors:
                    self.app._info("保留决策执行结果", msg + "\n" + "\n".join(errors[:6]))
                self._update_decision_bar()

    # ---------- 报告渲染 ----------
    def _render_report(self, report: fc.CompareReport):
        self._report = report
        dark = isDarkTheme()
        self.lbl_headline.setText(report.summary_headline)
        conf_role = {"high": "ok", "medium": "warn", "low": "danger"}.get(report.confidence_level, "gray")
        conf_txt = {"high": "高置信度", "medium": "中等置信度", "low": "低置信度"}.get(report.confidence_level, "")
        self.lbl_conf_badge.setText(f"{conf_txt} · 重合度 {report.overall_overlap * 100:.1f}%")
        self.lbl_conf_badge.setStyleSheet(f"{CDST.glass_pill_qss(dark, conf_role, radius=10, pad='3px 10px')} font-size:11px;font-weight:600;")
        self.lbl_conf_badge.show()
        if hasattr(self, "_summary_accent_bar"):
            self._summary_accent_bar.setStyleSheet(f"background:{CDST.c(dark, getattr(CDSTT, conf_role, CDSTT.clay))};border-radius:2px;")
        self.lbl_summary_detail.setText(f"{report.summary_detail}（分析耗时 {report.duration_sec:.2f}s）")

        self._clear_warnings()
        if report.warnings:
            for w in report.warnings[:5]:
                role = {"danger": "danger", "warn": "warn", "info": "info"}.get(w["level"], "gray")
                icon = {"danger": "[严重] ", "warn": "[注意] ", "info": "[提示] "}.get(w["level"], "")
                fg, fill, edge = CDST.sem(dark, role)
                bar = QLabel(f"{icon}{w['title']} — {w['detail']}", self.warn_container)
                bar.setWordWrap(True)
                bar.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
                bar.setStyleSheet(
                    f"background:{fill}; color:{fg}; border:1px solid {edge};"
                    f" border-radius:6px; padding:3px 8px; font-size:11px;"
                )
                self.warn_lay.addWidget(bar)
            self.warn_container.show()

        # 更新标签计数
        uniq_total = sum(len(v) for v in report.unique_by_folder.values())
        corrupt_total = sum(len(v) for v in report.corrupt_by_folder.values())
        dup_total = sum(len(v) for v in report.internal_dups.values())
        self.tabs.set_label(1, f"逐图画质 PK ({len(report.matched_groups)})")
        self.tabs.set_label(2, f"独有 / 异常图 ({uniq_total + corrupt_total + dup_total})")

        # 填充汇总表格
        ranked = sorted(report.folders, key=lambda s: s.rank)
        self._keep_checks.clear()
        t = self.overview_table
        t.setRowCount(len(ranked))
        for row, s in enumerate(ranked):
            cb_host = QWidget(t)
            cb_host.setStyleSheet("background:transparent;")
            chl = QHBoxLayout(cb_host)
            chl.setContentsMargins(6, 0, 0, 0)
            chl.setAlignment(Qt.AlignCenter)
            cb = CheckBox(cb_host)
            cb.setChecked(s.folder_idx in report.recommended_indices)
            cb.stateChanged.connect(lambda _=0: self._update_decision_bar())
            chl.addWidget(cb)
            t.setCellWidget(row, 0, cb_host)
            self._keep_checks[s.folder_idx] = cb

            rank_txt = f"#{s.rank} 🏆" if (s.rank == 1 and report.confidence_level != "low") else f"#{s.rank}"
            tag_prefix = f"[{_folder_tag(s.folder_idx)}] "
            items_data = (
                rank_txt,
                tag_prefix + s.name,
                f"{s.total_score:.1f}",
                f"{s.valid_count} / {s.corrupt_count}",
                _fmt_size(s.total_bytes),
                f"{s.median_width}×{s.median_height}",
                f"{s.score_sharpness:.1f}",
                f"{s.score_purity:.1f}",
                f"{s.wins}/{s.ties}/{s.losses} ({s.win_rate:.0f}%)",
                str(s.unique_non_ad_count),
                " · ".join(s.tags) if s.tags else "—",
            )
            for col_offset, val in enumerate(items_data, start=1):
                it = QTableWidgetItem(val)
                it.setData(Qt.UserRole, s.folder_idx)
                if col_offset == 2:
                    it.setToolTip(s.path)
                if col_offset == 11 and s.tags:
                    it.setToolTip(" · ".join(s.tags))
                if col_offset in (1, 3, 4, 7, 8, 10):
                    it.setTextAlignment(Qt.AlignCenter)
                # 综合分 / 排名 / 胜率语义着色，强化决策层次
                if col_offset == 1 and s.rank == 1 and report.confidence_level != "low":
                    it.setForeground(GE.parse_color(CDST.c(dark, CDSTT.ok)))
                elif col_offset == 3:
                    sc_role = "ok" if s.total_score >= 85 else ("warn" if s.total_score >= 65 else "danger")
                    it.setForeground(GE.parse_color(CDST.c(dark, getattr(CDSTT, sc_role))))
                elif col_offset == 9:
                    wr_role = "ok" if s.win_rate >= 60 else ("gray" if s.win_rate >= 30 else "warn")
                    it.setForeground(GE.parse_color(CDST.c(dark, CDSTT.text_2 if wr_role == "gray" else getattr(CDSTT, wr_role))))
                t.setItem(row, col_offset, it)
            t.setRowHeight(row, 38)
        if ranked:
            t.selectRow(0)
            self._refresh_folder_detail_card()

        # 更新 PK 组合下拉
        self._syncing_pair_combo = True
        try:
            self.pk_canvas.cb_left.clear()
            self.pk_canvas.cb_right.clear()
            for s in report.folders:
                label = f"{_folder_tag(s.folder_idx)} · {s.name}"
                self.pk_canvas.cb_left.addItem(label, s.folder_idx)
                self.pk_canvas.cb_right.addItem(label, s.folder_idx)
            left_idx = ranked[0].folder_idx if ranked else 0
            right_idx = ranked[1].folder_idx if len(ranked) >= 2 else left_idx
            self.pk_canvas.cb_left.setCurrentIndex(left_idx)
            self.pk_canvas.cb_right.setCurrentIndex(right_idx)
            self._pk_pair_indices = (left_idx, right_idx)
        finally:
            self._syncing_pair_combo = False
        self._populate_pk_list()

        # 更新独有图来源筛选
        self.cb_uniq_folder.blockSignals(True)
        self.cb_uniq_folder.clear()
        self.cb_uniq_folder.addItem("全部文件夹", -1)
        for s in report.folders:
            self.cb_uniq_folder.addItem(f"{_folder_tag(s.folder_idx)} · {s.name}", s.folder_idx)
        self.cb_uniq_folder.setCurrentIndex(0)
        self.cb_uniq_folder.blockSignals(False)
        self._populate_unique_table()

        self.btn_export_rep.setEnabled(True)
        self._update_decision_bar()

    def _switch_tab(self, index: int):
        self.stack.setCurrentIndex(index)
        if index == 1 and self._report is not None and self.pk_table.rowCount() > 0 and self.pk_table.currentRow() < 0:
            self.pk_table.selectRow(0)

    def _refresh_folder_detail_card(self):
        if self._report is None:
            return
        row = self.overview_table.currentRow()
        if row < 0:
            return
        it = self.overview_table.item(row, 1)
        if it is None:
            return
        fi = it.data(Qt.UserRole)
        s = next((x for x in self._report.folders if x.folder_idx == fi), None)
        if s is None:
            return
        self.lbl_ov_title.setText(f"[{_folder_tag(s.folder_idx)}] {s.name}  ·  总分 {s.total_score:.1f}  ·  {s.path}")
        self.btn_ov_open.setEnabled(Path(s.path).exists())
        dim_map = {
            "res": ("有效分辨率", s.score_resolution, 30),
            "sharp": ("同图清晰度", s.score_sharpness, 35),
            "purity": ("压缩纯净度", s.score_purity, 15),
            "comp": ("完整与健康", s.score_completeness, 20),
        }
        for key, (lbl_txt, val, mx) in dim_map.items():
            lbl, bar = self._dim_bars[key]
            lbl.setText(f"{lbl_txt} {val:.1f} / {mx}")
            bar.setValue(int(round(val * 10)))
        fmts = "、".join(f"{k}:{v}" for k, v in s.format_counts.items()) or "无"
        self.lbl_ov_meta.setText(
            f"格式构成：{fmts}   ·   像素分位(P10/中位/P90)：{s.p10_megapixels} / {s.median_megapixels} / {s.p90_megapixels} MP   ·   "
            f"清晰度分位：{s.sharpness_p10} / {s.sharpness_median} / {s.sharpness_p90}   ·   "
            f"JPEG 块效应中位：{s.blockiness_median:.3f}   ·   内重复 {s.internal_dup_pairs} 对   ·   假放大 {s.upscale_count} 张"
        )

    def _open_overview_folder(self, row: int, _col: int):
        if self._report is None or row < 0:
            return
        it = self.overview_table.item(row, 1)
        if it is None:
            return
        fi = it.data(Qt.UserRole)
        s = next((x for x in self._report.folders if x.folder_idx == fi), None)
        if s is not None:
            _reveal_path(s.path)

    # ---------- PK 视图 ----------
    def _on_pk_combo_changed(self):
        if self._syncing_pair_combo or self._report is None:
            return
        l_idx = self.pk_canvas.cb_left.currentData()
        r_idx = self.pk_canvas.cb_right.currentData()
        if l_idx is None:
            l_idx = self.pk_canvas.cb_left.currentIndex()
        if r_idx is None:
            r_idx = self.pk_canvas.cb_right.currentIndex()
        self._pk_pair_indices = (int(l_idx), int(r_idx))
        self._on_pk_selected()

    def _populate_pk_list(self):
        if self._report is None:
            return
        mode = self.cb_pk_filter.currentIndex()
        groups = list(self._report.matched_groups)
        rec_idx = self._report.recommended_indices[0] if len(self._report.recommended_indices) == 1 else -1
        if mode == 1:
            groups = sorted([g for g in groups if g.quality_evaluated], key=lambda g: g.margin, reverse=True)
        elif mode == 2:
            groups = [g for g in groups if g.quality_evaluated and not g.is_tie and rec_idx >= 0 and rec_idx not in g.winners]
        elif mode == 3:
            groups = [g for g in groups if g.color_diff or g.aspect_diff or g.border_diff or any(g.upscale_suspect.values())]
        elif mode == 4:
            groups = [g for g in groups if g.quality_evaluated and g.is_tie]
        self._pk_filtered = groups
        t = self.pk_table
        t.setRowCount(len(groups))
        for row, mg in enumerate(groups):
            win_str = "—" if not mg.quality_evaluated else ("平局" if mg.is_tie else "/".join(_folder_tag(fi) for fi in mg.winners))
            t.setItem(row, 0, QTableWidgetItem(f"#{mg.group_id}"))
            t.setItem(row, 1, QTableWidgetItem(f"{mg.avg_sim * 100:.1f}%"))
            t.setItem(row, 2, QTableWidgetItem(win_str))
            t.setItem(row, 3, QTableWidgetItem(f"{mg.margin:.1f}" if mg.quality_evaluated else "—"))
            t.setRowHeight(row, 32)
        if groups:
            t.selectRow(0)
        else:
            self.pk_canvas.load_pair("", "")

    def _on_pk_selected(self):
        if self._report is None:
            return
        row = self.pk_table.currentRow()
        if not (0 <= row < len(self._pk_filtered)):
            return
        mg = self._pk_filtered[row]
        req_l, req_r = self._pk_pair_indices
        l_fi, r_fi = req_l, req_r
        auto_l = auto_r = False
        if l_fi not in mg.members or r_fi not in mg.members:
            avail = sorted(mg.members.keys())
            if l_fi not in mg.members and avail:
                l_fi = avail[0]
                auto_l = True
            if r_fi not in mg.members and len(avail) >= 2:
                r_fi = next((k for k in avail if k != l_fi), avail[0])
                auto_r = True

        def _describe(pane, fi, auto_switched=False):
            rec = mg.members.get(fi)
            if rec is None:
                pane.set_info(f"[{_folder_tag(fi)}] 缺失此画面", "缺页", "该文件夹未包含此图片", False, False)
                return ""
            is_win = mg.quality_evaluated and (fi in mg.winners) and not mg.is_tie
            is_up = bool(mg.upscale_suspect.get(fi))
            badge = "疑似假放大" if is_up else ("胜出" if is_win else ("平局" if mg.is_tie and mg.quality_evaluated else ("自动切换" if auto_switched else "")))
            sc_txt = f"{mg.total_scores.get(fi, 0):.1f} 分" if mg.quality_evaluated else "未精算"
            switch_hint = " · 已自动切换展示" if auto_switched else ""
            meta = (
                f"{rec.width}×{rec.height} · {_fmt_size(rec.file_size)} · {rec.fmt} · {rec.bpp:.2f} bpp{switch_hint}\n"
                f"得分：{sc_txt}  |  块效应：{rec.blockiness:.2f}  |  原生高频：{rec.hf_residual:.2f}"
            )
            pane.set_info(f"[{_folder_tag(fi)}] {rec.name}", badge, meta, is_win, is_up)
            return rec.path

        lp = _describe(self.pk_canvas.pane_left, l_fi, auto_switched=auto_l)
        rp = _describe(self.pk_canvas.pane_right, r_fi, auto_switched=auto_r)
        self.pk_canvas.load_pair(lp, rp)
        # 后台预热相邻图组，键盘或点击切换更丝滑
        prefetch: list[str] = []
        for adj in (row - 1, row + 1):
            if 0 <= adj < len(self._pk_filtered):
                adj_mg = self._pk_filtered[adj]
                for fi in (req_l, req_r):
                    r_adj = adj_mg.members.get(fi)
                    if r_adj is not None:
                        prefetch.append(r_adj.path)
        if prefetch:
            self.pk_canvas.preload_paths(prefetch)

    # ---------- 独有 / 异常图视图 ----------
    def _populate_unique_table(self):
        if self._report is None:
            return
        kind = self.cb_uniq_kind.currentIndex()
        fi_filter = self.cb_uniq_folder.currentData()
        query = self.uniq_search.text().strip().casefold() if hasattr(self, "uniq_search") else ""
        rows: list[tuple[str, object]] = []
        name_map = {s.folder_idx: f"[{_folder_tag(s.folder_idx)}] {s.name}" for s in self._report.folders}
        if kind == 0:
            for fi, recs in self._report.unique_by_folder.items():
                if fi_filter not in (None, -1) and fi != fi_filter:
                    continue
                for r in recs:
                    if query and query not in r.name.casefold() and query not in r.path.casefold():
                        continue
                    rows.append((name_map.get(fi, ""), r))
        elif kind == 1:
            for fi, recs in self._report.corrupt_by_folder.items():
                if fi_filter not in (None, -1) and fi != fi_filter:
                    continue
                for r in recs:
                    if query and query not in r.name.casefold() and query not in r.path.casefold():
                        continue
                    rows.append((name_map.get(fi, ""), r))
        else:
            for fi, pairs in self._report.internal_dups.items():
                if fi_filter not in (None, -1) and fi != fi_filter:
                    continue
                for r1, r2, sim in pairs:
                    if query and not any(query in x.casefold() for x in (r1.name, r2.name, r1.path, r2.path)):
                        continue
                    rows.append((name_map.get(fi, ""), (r1, r2, sim)))

        self._unique_rows = rows
        t = self.unique_table
        t.setRowCount(len(rows))
        for row, (src_lbl, payload) in enumerate(rows):
            if kind == 2:
                r1, r2, sim = payload
                t.setItem(row, 0, QTableWidgetItem(src_lbl))
                t.setItem(row, 1, QTableWidgetItem(f"{r1.name} ≈ {r2.name}"))
                t.setItem(row, 2, QTableWidgetItem(f"{_fmt_size(r1.file_size)} / {_fmt_size(r2.file_size)}"))
                t.setItem(row, 3, QTableWidgetItem(r1.fmt))
                t.setItem(row, 4, QTableWidgetItem(f"相似 {sim * 100:.1f}%"))
                t.setItem(row, 5, QTableWidgetItem(r2.path))
            else:
                r = payload
                status = f"损坏：{r.error}" if r.corrupt else (f"疑似广告：{r.ad_reason}" if r.ad_flag else "独有正常图片")
                t.setItem(row, 0, QTableWidgetItem(src_lbl))
                t.setItem(row, 1, QTableWidgetItem(r.name))
                t.setItem(row, 2, QTableWidgetItem("—" if r.corrupt else f"{r.width}×{r.height} / {_fmt_size(r.file_size)}"))
                t.setItem(row, 3, QTableWidgetItem(r.fmt or "—"))
                t.setItem(row, 4, QTableWidgetItem(status))
                t.setItem(row, 5, QTableWidgetItem(r.path))
            t.setRowHeight(row, 32)
        self._sync_copy_unique_btn()

    def _sync_copy_unique_btn(self):
        can = (
            self._report is not None
            and self.cb_uniq_kind.currentIndex() == 0
            and bool(self.unique_table.selectedIndexes())
            and not self._running
            and not self._disposing
        )
        self.btn_copy_unique.setEnabled(can)

    def _open_unique_item(self, row: int, _col: int):
        if 0 <= row < len(self._unique_rows):
            payload = self._unique_rows[row][1]
            target = payload[1].path if isinstance(payload, tuple) else payload.path
            _reveal_path(target)

    def _on_unique_context_menu(self, pos):
        row = self.unique_table.rowAt(pos.y())
        if not (0 <= row < len(self._unique_rows)):
            return
        if not any(ix.row() == row for ix in self.unique_table.selectedIndexes()):
            self.unique_table.selectRow(row)
        payload = self._unique_rows[row][1]
        target = payload[1].path if isinstance(payload, tuple) else payload.path
        menu = QMenu(self)
        menu.setStyleSheet(GE.glass_menu_qss(isDarkTheme()))
        act_open = menu.addAction("打开原图", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(target)) if Path(target).exists() else None)
        act_open.setEnabled(Path(target).exists())
        menu.addAction("在资源管理器中定位", lambda: _reveal_path(target))
        if self.cb_uniq_kind.currentIndex() == 0:
            menu.addSeparator()
            act_cp = menu.addAction("补全复制到保留文件夹", self._copy_selected_unique)
            act_cp.setEnabled(not self._running and not self._disposing)
        menu.exec(self.unique_table.viewport().mapToGlobal(pos))

    def _do_copy_unique_to(self, picked: list, target_s):
        to_copy = [r for r in picked if r.folder_idx != target_s.folder_idx]
        if not to_copy:
            self.show_toast("所选图片已位于目标保留文件夹中", "warn")
            return
        copied, errs = fc.copy_unique_images_to_folder(to_copy, Path(target_s.path))
        msg = f"已补全复制 {copied} 张图片到「{target_s.name}」" + (f"，{len(errs)} 张失败" if errs else "")
        self.show_toast(msg, "ok" if not errs else "warn")
        if errs:
            self.app._info("复制结果", msg + "\n" + "\n".join(errs[:5]))

    def _copy_selected_unique(self):
        if self._report is None or self.cb_uniq_kind.currentIndex() != 0:
            return
        rows = sorted({ix.row() for ix in self.unique_table.selectedIndexes()})
        picked = [self._unique_rows[r][1] for r in rows if 0 <= r < len(self._unique_rows)]
        if not picked:
            return
        keep_indices = [fi for fi, cb in self._keep_checks.items() if cb.isChecked()]
        if not keep_indices:
            self.app._info("无法复制", "请先在「综合对比与保留决策」页签勾选至少一个保留文件夹。")
            return
        keep_summaries = sorted(
            [s for s in self._report.folders if s.folder_idx in keep_indices],
            key=lambda s: s.rank,
        )
        if not keep_summaries:
            return
        if len(keep_summaries) == 1:
            self._do_copy_unique_to(picked, keep_summaries[0])
            return
        # 勾选多个保留目录时弹窗菜单明确指定目标，防止静默错拷
        menu = QMenu(self)
        menu.setStyleSheet(GE.glass_menu_qss(isDarkTheme()))
        for s in keep_summaries:
            menu.addAction(
                f"复制到 [#{s.rank}] {_folder_tag(s.folder_idx)} · {s.name}",
                lambda _=False, target=s: self._do_copy_unique_to(picked, target),
            )
        menu.exec(self.btn_copy_unique.mapToGlobal(self.btn_copy_unique.rect().bottomLeft()))

    # ---------- 保留决策与导出 ----------
    def _update_decision_bar(self):
        if self._report is None:
            self.btn_execute.setEnabled(False)
            self.lbl_decision.setText("尚未生成对比报告")
            return
        kept = [s for s in self._report.folders if self._keep_checks.get(s.folder_idx) and self._keep_checks[s.folder_idx].isChecked()]
        drop = [s for s in self._report.folders if s not in kept]
        reclaim = sum(s.total_bytes for s in drop)
        mode_idx = self.cb_dispose_mode.currentIndex()
        verb = ("隔离", "移入回收站", "永久删除")[mode_idx]
        self.lbl_decision.setText(f"保留 {len(kept)} 个文件夹  ·  待{verb} {len(drop)} 个文件夹（预计释放 {_fmt_size(reclaim)}）")
        self.btn_execute.setText(f"{verb} {len(drop)} 个目录" if drop else "执行保留决策")
        can_exec = bool(kept) and bool(drop) and not self._running and not self._disposing
        self.btn_execute.setEnabled(can_exec)
        dark = isDarkTheme()
        is_del = (mode_idx == 2)
        fg = CDST.c(dark, CDSTT.danger if is_del else CDSTT.clay)
        fg_hover = GE.parse_color(fg).lighter(112).name() if is_del else CDST.c(dark, CDST.CLAY_HOVER)
        on_fg = "#ffffff" if is_del else CDST.c(dark, CDSTT.text_on_clay)
        dis_bg = "rgba(255,255,255,0.05)" if dark else "rgba(28,24,20,0.05)"
        dis_fg = "rgba(255,255,255,0.32)" if dark else "rgba(28,24,20,0.34)"
        qss = (
            f"PrimaryPushButton {{ background:{fg}; color:{on_fg}; border:1px solid {fg};"
            f" border-radius:8px; padding:5px 14px; font-weight:600; outline:none; }}"
            f"PrimaryPushButton:hover {{ background:{fg_hover}; border-color:{fg_hover}; }}"
            f"PrimaryPushButton:disabled {{ background:{dis_bg}; color:{dis_fg}; border-color:{CDST.c(dark, CDSTT.border)}; }}"
        )
        setCustomStyleSheet(self.btn_execute, qss, qss)
        GE.set_primary_button_icon_colors(self.btn_execute, on_fg, dis_fg)

    def _open_export_menu(self):
        if self._report is None:
            return
        menu = QMenu(self)
        menu.setStyleSheet(GE.glass_menu_qss(isDarkTheme()))
        menu.addAction("导出 HTML 可视化报告（推荐）", lambda: self._export_report("html"))
        menu.addAction("导出 Markdown 报告", lambda: self._export_report("md"))
        menu.addAction("导出 CSV 明细表", lambda: self._export_report("csv"))
        menu.exec(self.btn_export_rep.mapToGlobal(self.btn_export_rep.rect().bottomLeft()))

    def _export_report(self, fmt: str):
        if self._report is None:
            return
        ext_map = {
            "html": ("HTML 报告 (*.html)", f"文件夹对比报告_{time.strftime('%Y%m%d_%H%M%S')}.html"),
            "md": ("Markdown 报告 (*.md)", f"文件夹对比报告_{time.strftime('%Y%m%d_%H%M%S')}.md"),
            "csv": ("CSV 文件 (*.csv)", f"文件夹对比报告_{time.strftime('%Y%m%d_%H%M%S')}.csv"),
        }
        flt, default_name = ext_map[fmt]
        out_path, _ = QFileDialog.getSaveFileName(self, "导出对比报告", default_name, flt)
        if not out_path:
            return
        try:
            if fmt == "html":
                fc.export_report_html(self._report, Path(out_path))
            elif fmt == "md":
                fc.export_report_markdown(self._report, Path(out_path))
            else:
                fc.export_report_csv(self._report, Path(out_path))
            self.show_toast(f"已导出报告：{Path(out_path).name}", "ok")
        except Exception as exc:
            self.app._info("导出报告失败", str(exc))

    def _execute_decision(self):
        if self._report is None or self._running or self._disposing:
            return
        kept = [s for s in self._report.folders if self._keep_checks.get(s.folder_idx) and self._keep_checks[s.folder_idx].isChecked()]
        drop = [s for s in self._report.folders if s not in kept]
        if not kept or not drop:
            return
        mode = ("quarantine", "recycle", "delete")[self.cb_dispose_mode.currentIndex()]
        verb = {"quarantine": "移入隔离区", "recycle": "移入系统回收站", "delete": "永久删除"}[mode]
        reclaim = _fmt_size(sum(s.total_bytes for s in drop))
        keep_lines = "\n".join(f"  ✓ {s.name}（{s.path}）" for s in kept)
        drop_lines = "\n".join(f"  ✕ {s.name} · {s.total_files} 张 / {_fmt_size(s.total_bytes)}（{s.path}）" for s in drop)
        warn_extra = ""
        if self._report.confidence_level == "low":
            warn_extra = "\n【高风险提醒】当前内容重合度过低，可能不是同一套图集！\n"
        missing_n = sum(s.unique_non_ad_count for s in drop)
        if missing_n > 0:
            warn_extra += f"\n提示：待处置目录中共有 {missing_n} 张未在保留目录匹配到的非广告独有图。\n"
        title = "危险操作：永久删除文件夹" if mode == "delete" else f"确认{verb}"
        content = (
            f"{warn_extra}将保留：\n{keep_lines}\n\n"
            f"将{verb}（预计释放 {reclaim}）：\n{drop_lines}\n\n确认执行？"
        )
        if not self.app._ask(title, content):
            return
        q_override = getattr(self.app, "_quarantine_override", None)
        custom_qdir = str(self.app.cfg.get("quarantine_dir", "") or "").strip() if hasattr(self.app, "cfg") else ""
        q_root = None
        q_resolver = None
        if mode == "quarantine":
            if q_override is not None:
                q_root = Path(q_override)
            elif custom_qdir:
                q_root = Path(custom_qdir).expanduser().resolve()
            else:
                # 未指定自定义隔离目录时优先同盘根目录隔离，避免跨盘爆 C 盘
                q_resolver = lambda src_dir: Path(src_dir.resolve().anchor) / af.QUARANTINE_NAME
        drop_paths = [s.path for s in drop]
        self._disposing = True
        self._set_busy_ui(True)

        def _worker():
            used_qs: list[str] = []
            try:
                done_n, errors, ok_dirs = fc.dispose_folders(
                    drop_paths, mode, q_root, af.log_jsonl,
                    quarantine_resolver=q_resolver,
                    used_quarantines_out=used_qs,
                )
            except Exception as exc:
                done_n, errors, ok_dirs = 0, [str(exc)], []
            self._event_q.put(("disposed", (done_n, errors, ok_dirs, mode, used_qs)))

        threading.Thread(target=_worker, daemon=True).start()

    def _fit_overview_columns(self):
        t = getattr(self, "overview_table", None)
        if t is None:
            return
        fixed_others = (52, 72, 68, 76, 96, 96, 68, 68, 122, 56, 160)
        avail = max(0, t.viewport().width() - 2)
        extra = avail - sum(fixed_others)
        # 宽屏时把多余宽度分配给「文件夹」列，窄屏保持 160px 最小可读宽度并启用横向滚动
        t.setColumnWidth(2, max(160, extra))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_overview_columns()

    def refresh_custom_theme(self):
        dark = isDarkTheme()
        accent = CDST.c(dark, CDSTT.clay)
        txt = CDST.c(dark, CDSTT.text)
        bdr = CDST.c(dark, CDSTT.border)
        track = CDST.c(dark, CDSTT.seg_track)
        bar_bg = CDST.c(dark, CDSTT.surface0 if not dark else CDSTT.glass_bar)
        if hasattr(self, "decision_bar"):
            self.decision_bar.setStyleSheet(
                f"QFrame#compareDecisionBar {{ background:{bar_bg}; border-top:1px solid {bdr}; margin:0 1px; }}"
            )
        if hasattr(self, "tabs"):
            self.tabs.refresh_theme()
        self._rebuild_chips()
        self.lbl_headline.setStyleSheet(f"font-size:15px;font-weight:700;color:{txt};background:transparent;")
        self.lbl_ov_title.setStyleSheet(f"font-size:13px;font-weight:600;color:{txt};background:transparent;")
        dim_colors = {
            "res": CDST.c(dark, CDSTT.clay),
            "sharp": CDST.c(dark, CDSTT.info),
            "purity": CDST.c(dark, CDSTT.ok),
            "comp": CDST.c(dark, CDSTT.warn),
        }
        for key, (_, bar) in getattr(self, "_dim_bars", {}).items():
            col_c = dim_colors.get(key, accent)
            bar.setStyleSheet(
                f"QProgressBar {{ background:{track}; border:none; border-radius:3px; }}"
                f"QProgressBar::chunk {{ background:{col_c}; border-radius:3px; }}"
            )
        if hasattr(self, "pk_canvas"):
            self.pk_canvas.pane_left.update()
            self.pk_canvas.pane_right.update()
        self._update_decision_bar()
        self._fit_overview_columns()
        sb_c = "rgba(255,255,255,0.22)" if dark else "rgba(28,24,20,0.20)"
        self._chips_scroll.setStyleSheet(
            f"QScrollArea {{ background:transparent; border:none; }}"
            f"QScrollBar:horizontal {{ background:transparent; height:5px; margin:0; }}"
            f"QScrollBar::handle:horizontal {{ background:{sb_c}; border-radius:2px; min-width:28px; }}"
            f"QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{ background:none; width:0; }}"
        )
        self._chips_scroll.viewport().setStyleSheet("background:transparent;")
        if self._report is not None:
            conf_role = {"high": "ok", "medium": "warn", "low": "danger"}.get(self._report.confidence_level, "gray")
            self.lbl_conf_badge.setStyleSheet(
                f"{CDST.glass_pill_qss(dark, conf_role, radius=10, pad='3px 10px')} font-size:11px;font-weight:600;"
            )
            if hasattr(self, "_summary_accent_bar"):
                self._summary_accent_bar.setStyleSheet(
                    f"background:{CDST.c(dark, getattr(CDSTT, conf_role, CDSTT.clay))};border-radius:2px;"
                )

    def keyPressEvent(self, event):
        from PySide6.QtWidgets import QLineEdit as _QLineEdit
        if (hasattr(self, "tabs") and self.tabs.current_index() == 1
                and not isinstance(self.focusWidget(), (_QLineEdit, SearchLineEdit))
                and self._report is not None):
            k = event.key()
            if k == Qt.Key_0:
                self.pk_canvas.set_zoom(1.0)
                event.accept()
                return
            if k == Qt.Key_1:
                self.pk_canvas.set_zoom(1.0)
                event.accept()
                return
            if k == Qt.Key_2:
                self.pk_canvas.set_zoom(2.0)
                event.accept()
                return
            if k == Qt.Key_4:
                self.pk_canvas.set_zoom(4.0)
                event.accept()
                return
            if k in (Qt.Key_BracketLeft, Qt.Key_PageUp) and self.pk_table.rowCount() > 0:
                r = max(0, self.pk_table.currentRow() - 1)
                self.pk_table.selectRow(r)
                event.accept()
                return
            if k in (Qt.Key_BracketRight, Qt.Key_PageDown) and self.pk_table.rowCount() > 0:
                r = min(self.pk_table.rowCount() - 1, self.pk_table.currentRow() + 1)
                self.pk_table.selectRow(r)
                event.accept()
                return
        super().keyPressEvent(event)

    def reject(self):
        if self._disposing:
            self.show_toast("请等待文件夹处置完成", "warn")
            return
        self._cancel.set()
        super().reject()

    def closeEvent(self, event):
        if self._disposing:
            self.show_toast("请等待文件夹处置完成", "warn")
            event.ignore()
            return
        self._cancel.set()
        self._poll_timer.stop()
        if hasattr(self, "pk_canvas"):
            self.pk_canvas.stop()
        super().closeEvent(event)
