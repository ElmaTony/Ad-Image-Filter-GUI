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
    QCursor,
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


def _reveal_path(path_str: str, *, toast_cb=None) -> bool:
    p = Path(path_str)
    if p.exists():
        if os.name == "nt" and p.is_file():
            norm_p = os.path.normpath(str(p))
            if not any(ch in norm_p for ch in ('"', "\n", "\r")):
                try:
                    subprocess.Popen(f'explorer.exe /select,"{norm_p}"')
                    return True
                except Exception:
                    pass
        target = p if p.is_dir() else p.parent
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        return True
    if callable(toast_cb):
        toast_cb("文件或目录已不存在，可能已被移动或删除", "warn")
    return False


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
    """并排对比中的单侧画布，支持滚轮缩放、DPR 适配缓存与高倍像素对齐绘制。"""

    def __init__(self, side: str, canvas: "SyncCompareCanvas", parent=None):
        super().__init__(parent)
        self._side = side
        self._canvas = canvas
        self._pix: QPixmap | None = None
        self._fit_cache_key: tuple | None = None
        self._fit_cache_pix: QPixmap | None = None
        self._fit_defer_timer = QTimer(self)
        self._fit_defer_timer.setSingleShot(True)
        self._fit_defer_timer.setInterval(120)
        self._fit_defer_timer.timeout.connect(self._build_deferred_fit_pixmap)
        self._fit_pending_size: tuple[float, float] | None = None
        self._error = ""
        self._loading = False
        self._title = ""
        self._badge = ""
        self._meta = ""
        self._is_winner = False
        self._is_upscale = False
        self._drag_start: QPointF | None = None
        self._pan0 = (0.5, 0.5)
        self._hovered = False
        self._f_top = QFont("Microsoft YaHei UI")
        self._f_top.setPixelSize(12)
        self._f_top.setBold(True)
        self._f_badge = QFont("Microsoft YaHei UI")
        self._f_badge.setPixelSize(10)
        self._f_badge.setBold(True)
        self._f_meta = QFont("Microsoft YaHei UI")
        self._f_meta.setPixelSize(11)
        self._f_msg = QFont("Microsoft YaHei UI")
        self._f_msg.setPixelSize(12)
        self._f_zoom = QFont("Microsoft YaHei UI")
        self._f_zoom.setPixelSize(10)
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
            # 切图异步解码期间立即清空旧图，彻底避免“旧图配新标题/新分数”错位闪烁
            self._pix = None
            self._fit_cache_key = None
            self._fit_cache_pix = None
            self._fit_pending_size = None
            self._fit_defer_timer.stop()
            self._error = ""
        self.update()

    def set_pixmap(self, pix: QPixmap | None, error: str = ""):
        self._loading = False
        self._pix = pix
        self._fit_cache_key = None
        self._fit_cache_pix = None
        self._fit_pending_size = None
        self._fit_defer_timer.stop()
        self._error = error
        self.update()

    def enterEvent(self, event):
        self._hovered = True
        if self._canvas.zoom > 1.01:
            self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        if self._canvas.zoom > 1.01:
            self.update()
        super().leaveEvent(event)

    def _fit_source_pixmap(self) -> QPixmap | None:
        if self._pix is None or self._pix.isNull():
            return None
        # 1.0x 复位态优先用 1800px 预览图，避免窗口缩放时对 4K 原图反复软件重采样
        p_str = self._canvas._left_path if self._side == "left" else self._canvas._right_path
        preview = self._canvas._pix_cache.get(p_str) if p_str else None
        if preview is not None and not preview.isNull() and preview.width() < self._pix.width():
            return preview
        return self._pix

    def _build_deferred_fit_pixmap(self):
        if self._fit_pending_size is None:
            return
        src = self._fit_source_pixmap()
        if src is None or src.isNull():
            return
        tw, th = self._fit_pending_size
        dpr = max(1.0, min(3.0, float(self.devicePixelRatioF())))
        pw = max(1, int(round(tw * dpr)))
        ph = max(1, int(round(th * dpr)))
        if pw >= src.width() and ph >= src.height():
            return
        key = (int(src.cacheKey()), pw, ph)
        if self._fit_cache_key == key and self._fit_cache_pix is not None:
            return
        scaled = src.scaled(pw, ph, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        if dpr > 1.0:
            scaled.setDevicePixelRatio(dpr)
        self._fit_cache_key = key
        self._fit_cache_pix = scaled
        self.update()

    def _get_fit_pixmap(self, target_w: float, target_h: float) -> QPixmap | None:
        src = self._fit_source_pixmap()
        if src is None or src.isNull():
            return None
        dpr = max(1.0, min(3.0, float(self.devicePixelRatioF())))
        pw = max(1, int(round(target_w * dpr)))
        ph = max(1, int(round(target_h * dpr)))
        if pw >= src.width() and ph >= src.height():
            return src
        key = (int(src.cacheKey()), pw, ph)
        if self._fit_cache_key == key and self._fit_cache_pix is not None:
            return self._fit_cache_pix
        # 缩放窗口/拖分隔条期间不在 paintEvent 同步做 SmoothTransformation，防抖 120ms 后再生成 DPR 清晰贴图
        self._fit_pending_size = (target_w, target_h)
        if not self._fit_defer_timer.isActive():
            self._fit_defer_timer.start()
        return src

    def paintEvent(self, _event):
        dark = isDarkTheme()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rf = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        bg = GE.parse_color(CDST.c(dark, CDSTT.surface3))
        bdr = GE.parse_color(CDST.c(dark, CDSTT.ok if self._is_winner else CDSTT.border))
        p.setBrush(bg)
        p.setPen(QPen(bdr, 1.5 if self._is_winner else 1.0))
        p.drawRoundedRect(rf, 10.0, 10.0)

        img_rect = rf.adjusted(6, 30, -6, -48)
        if self._pix is not None and not self._pix.isNull() and img_rect.width() > 8 and img_rect.height() > 8:
            iw, ih = float(self._pix.width()), float(self._pix.height())
            fit_scale = min(img_rect.width() / max(1.0, iw), img_rect.height() / max(1.0, ih))
            zoom = self._canvas.zoom
            dw = iw * fit_scale * zoom
            dh = ih * fit_scale * zoom
            cx_n, cy_n = self._canvas.center_norm
            # 各侧按自身实际绘制尺度二次钳位，兼顾不同画幅比例的独立平移体验
            if dw <= img_rect.width() + 0.5:
                cx_n = 0.5
            else:
                half_x = (img_rect.width() * 0.5) / dw
                cx_n = max(half_x, min(1.0 - half_x, cx_n))
            if dh <= img_rect.height() + 0.5:
                cy_n = 0.5
            else:
                half_y = (img_rect.height() * 0.5) / dh
                cy_n = max(half_y, min(1.0 - half_y, cy_n))
            draw_x = img_rect.center().x() - dw * cx_n
            draw_y = img_rect.center().y() - dh * cy_n
            dst_full = QRectF(draw_x, draw_y, dw, dh)
            vis_dst = dst_full.intersected(img_rect)
            p.save()
            p.setClipRect(img_rect)
            if not vis_dst.isEmpty() and dw > 1.0 and dh > 1.0:
                if zoom <= 1.01:
                    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
                    fit_pm = self._get_fit_pixmap(dw, dh)
                    if fit_pm is not None:
                        p.drawPixmap(dst_full.toRect(), fit_pm)
                else:
                    # 高倍放大（>=2.5x）切最近邻呈现真实像素锐度与压缩块效应，绘制提速 3×+
                    p.setRenderHint(QPainter.SmoothPixmapTransform, zoom < 2.5)
                    sx0 = min(iw - 1.0, max(0.0, (vis_dst.left() - draw_x) * iw / dw))
                    sy0 = min(ih - 1.0, max(0.0, (vis_dst.top() - draw_y) * ih / dh))
                    sx1 = min(iw, max(sx0 + 1.0, (vis_dst.right() - draw_x) * iw / dw))
                    sy1 = min(ih, max(sy0 + 1.0, (vis_dst.bottom() - draw_y) * ih / dh))
                    src_sub = QRectF(sx0, sy0, sx1 - sx0, sy1 - sy0)
                    p.drawPixmap(vis_dst, self._pix, src_sub)
            if zoom > 1.01 and (self._hovered or self._side == "right"):
                z_txt = f"{zoom:.2g}x · 双击复位"
                fmz = QFontMetrics(self._f_zoom)
                zw = fmz.horizontalAdvance(z_txt) + 14
                zr = QRectF(img_rect.right() - zw - 8, img_rect.bottom() - 26, zw, 20)
                pill_bg = QColor(20, 22, 26, 192) if dark else QColor(255, 255, 255, 226)
                pill_bd = QColor(255, 255, 255, 58) if dark else QColor(28, 24, 20, 42)
                pill_fg = QColor("#F5F5F5") if dark else GE.parse_color(CDST.c(dark, CDSTT.text))
                p.setBrush(pill_bg)
                p.setPen(QPen(pill_bd, 1.0))
                p.drawRoundedRect(zr, 10.0, 10.0)
                p.setFont(self._f_zoom)
                p.setPen(pill_fg)
                p.drawText(zr, Qt.AlignCenter, z_txt)
            p.restore()
        else:
            p.setPen(GE.parse_color(CDST.c(dark, CDSTT.text_3)))
            p.setFont(self._f_msg)
            if self._loading:
                msg = "正在加载高清原图…"
            elif self._error:
                msg = self._error if self._error.startswith(("该文件夹", "暂无")) else f"加载失败：{self._error}"
            else:
                msg = "暂无预览"
            p.drawText(img_rect, Qt.AlignCenter | Qt.TextWordWrap, msg)

        # 顶部标签栏：按实际徽章宽度动态计算标题可用宽度，绝不撞车
        bw_reserved = 16
        if self._badge:
            badge_role = "warn" if self._is_upscale else ("ok" if self._is_winner else "gray")
            fg_b, fill_b, edge_b = CDST.sem(dark, badge_role)
            fmb = QFontMetrics(self._f_badge)
            bw = fmb.horizontalAdvance(self._badge) + 14
            br = QRectF(rf.right() - bw - 8, rf.top() + 5, bw, 20)
            p.setBrush(GE.parse_color(fill_b))
            p.setPen(QPen(GE.parse_color(edge_b), 1.0))
            p.drawRoundedRect(br, 10.0, 10.0)
            p.setFont(self._f_badge)
            p.setPen(GE.parse_color(fg_b))
            p.drawText(br, Qt.AlignCenter, self._badge)
            bw_reserved = int(bw) + 22

        p.setFont(self._f_top)
        p.setPen(GE.parse_color(CDST.c(dark, CDSTT.text)))
        fm = QFontMetrics(self._f_top)
        title_w = max(40, int(rf.width()) - bw_reserved - 10)
        p.drawText(QRectF(rf.left() + 10, rf.top() + 4, title_w, 22),
                   Qt.AlignLeft | Qt.AlignVCenter, fm.elidedText(self._title, Qt.ElideMiddle, title_w))

        # 底部两行指标栏：逐行独立省略绘制，杜绝换行折行导致的高度裁切
        p.setFont(self._f_meta)
        fm_m = QFontMetrics(self._f_meta)
        meta_lines = (self._meta or "").splitlines()
        avail_mw = max(40, int(rf.width()) - 20)
        if len(meta_lines) >= 2:
            p.setPen(GE.parse_color(CDST.c(dark, CDSTT.text_2)))
            p.drawText(QRectF(rf.left() + 10, rf.bottom() - 42, avail_mw, 18),
                       Qt.AlignLeft | Qt.AlignVCenter, fm_m.elidedText(meta_lines[0], Qt.ElideRight, avail_mw))
            p.setPen(GE.parse_color(CDST.c(dark, CDSTT.text_3)))
            elide_mode = Qt.ElideMiddle if ("\\" in meta_lines[1] or "/" in meta_lines[1]) else Qt.ElideRight
            p.drawText(QRectF(rf.left() + 10, rf.bottom() - 23, avail_mw, 18),
                       Qt.AlignLeft | Qt.AlignVCenter, fm_m.elidedText(meta_lines[1], elide_mode, avail_mw))
        elif meta_lines:
            p.setPen(GE.parse_color(CDST.c(dark, CDSTT.text_2)))
            p.drawText(QRectF(rf.left() + 10, rf.bottom() - 36, avail_mw, 26),
                       Qt.AlignLeft | Qt.AlignVCenter, fm_m.elidedText(meta_lines[0], Qt.ElideRight, avail_mw))

    def _img_draw_metrics(self, zoom: float | None = None):
        img_rect = QRectF(self.rect()).adjusted(6, 30, -6, -48)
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

    def _anchor_rel_at(self, pos: QPointF):
        img_rect, dw, dh = self._img_draw_metrics()
        if dw <= 1.0 or dh <= 1.0 or not img_rect.contains(pos):
            return None
        # 与 paintEvent 保持一致：先按本侧实际绘制尺寸钳位，避免异画幅图片放大缩放跳动
        cx_n, cy_n = self._clamp_center(self._canvas.center_norm[0], self._canvas.center_norm[1])
        draw_x = img_rect.center().x() - dw * cx_n
        draw_y = img_rect.center().y() - dh * cy_n
        px, py = pos.x(), pos.y()
        # 光标落在留白区时将锚点钳位在图像边界内 [0, 1]，杜绝猛跳
        anchor_u = max(0.0, min(1.0, (px - draw_x) / dw))
        anchor_v = max(0.0, min(1.0, (py - draw_y) / dh))
        off_x = (img_rect.center().x() - px) / img_rect.width()
        off_y = (img_rect.center().y() - py) / img_rect.height()
        return (anchor_u, anchor_v, off_x, off_y, img_rect.width(), img_rect.height(),
                dw / max(1e-6, self._canvas.zoom), dh / max(1e-6, self._canvas.zoom))

    def wheelEvent(self, event):
        if self._pix is None:
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = 1.25 if delta > 0 else (1.0 / 1.25)
        self._canvas.adjust_zoom(factor, anchor_rel=self._anchor_rel_at(event.position()))
        event.accept()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self._pix is not None and self._canvas.zoom > 1.02:
            self._drag_start = event.position()
            # 按本侧已生效的中心点起步，避免异画幅拖动前段出现空走粘滞
            self._pan0 = self._clamp_center(self._canvas.center_norm[0], self._canvas.center_norm[1])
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
            nx, ny = self._canvas._clamp_unified(self._pan0[0] - d.x() / dw, self._pan0[1] - d.y() / dh)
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

    def mouseDoubleClickEvent(self, event):
        if self._pix is None or self._pix.isNull():
            return
        if self._canvas.zoom > 1.1:
            self._canvas.set_zoom(1.0)
        else:
            self._canvas.adjust_zoom(2.0 / max(1e-6, self._canvas.zoom), anchor_rel=self._anchor_rel_at(event.position()))

    def contextMenuEvent(self, event):
        path_str = self._canvas._left_path if self._side == "left" else self._canvas._right_path
        menu = GE.create_glass_menu(self, isDarkTheme(), menu_cls=QMenu)
        if path_str:
            act_open = menu.addAction("打开原图", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(path_str)) if Path(path_str).exists() else None)
            act_reveal = menu.addAction("在资源管理器中定位", lambda: _reveal_path(path_str))
            if not Path(path_str).exists():
                act_open.setEnabled(False)
                act_reveal.setEnabled(False)
            menu.addSeparator()
        menu.addAction("复位适配 (1.0x)", lambda: self._canvas.set_zoom(1.0))
        menu.addAction("放大至 2x", lambda: self._canvas.set_zoom(2.0))
        menu.addAction("放大至 4x", lambda: self._canvas.set_zoom(4.0))
        menu.exec(event.globalPos())


class SyncCompareCanvas(QWidget):
    """左右并排高清同步缩放看图画布（有界 2 线程解码池 + 后台 RGB32 转换 + 96MB LRU + 高倍原图按需升级 + 相邻预加载）。"""

    _CACHE_MAX = 32
    _CACHE_MAX_BYTES = 96 * 1024 * 1024
    _FULL_CACHE_MAX = 4
    _FULL_CACHE_MAX_BYTES = 80 * 1024 * 1024
    _PREVIEW_MAX_DIM = 1800
    _FULL_MAX_DIM = 4096
    _STAT_TTL = 2.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self.zoom = 1.0
        self.center_norm = (0.5, 0.5)
        self.keep_zoom_on_switch = False
        self._left_path = ""
        self._right_path = ""
        self._req_gen = 0
        self._result_q: queue.Queue = queue.Queue()
        self._pix_cache: "OrderedDict[str, QPixmap]" = OrderedDict()
        # path -> (size, mtime, pix_bytes, orig_max_dim, last_stat_ts)
        self._pix_meta: dict[str, tuple[int, float, int, int, float]] = {}
        self._pix_bytes_total = 0
        self._full_cache: "OrderedDict[str, QPixmap]" = OrderedDict()
        self._full_meta: dict[str, tuple[int, float, int, float]] = {}
        self._full_bytes_total = 0
        self._full_loaded: set[str] = set()
        self._full_requested: set[str] = set()
        self._decoding: set[tuple[str, bool]] = set()
        self._queued_hi: set[tuple[str, bool]] = set()
        self._queued_lo: set[str] = set()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._hi_q: deque = deque()
        self._lo_q: deque = deque()
        self._stopped = False
        self._custom_swap_cb = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        bar_top = QHBoxLayout()
        bar_top.setSpacing(6)
        bar_top.addWidget(CaptionLabel("左", self))
        self.cb_left = ComboBox(self)
        self.cb_left.setFixedHeight(28)
        self.cb_left.setMinimumWidth(96)
        self.cb_left.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        bar_top.addWidget(self.cb_left, 1)
        self.btn_swap = PushButton("互换", self)
        self.btn_swap.setFixedHeight(28)
        self.btn_swap.setMinimumWidth(52)
        self.btn_swap.setToolTip("左右互换对比图片")
        self.btn_swap.setFocusPolicy(Qt.NoFocus)
        self.btn_swap.clicked.connect(self._swap_sides)
        bar_top.addWidget(self.btn_swap)
        bar_top.addWidget(CaptionLabel("右", self))
        self.cb_right = ComboBox(self)
        self.cb_right.setFixedHeight(28)
        self.cb_right.setMinimumWidth(96)
        self.cb_right.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        bar_top.addWidget(self.cb_right, 1)
        lay.addLayout(bar_top)

        bar_zoom = QHBoxLayout()
        bar_zoom.setSpacing(6)
        self.cb_keep_zoom = CheckBox("保持缩放", self)
        self.cb_keep_zoom.setFixedHeight(26)
        self.cb_keep_zoom.setMinimumWidth(90)
        self.cb_keep_zoom.setToolTip("切换下一组对比图时保持当前倍率与观察位置")
        self.cb_keep_zoom.stateChanged.connect(lambda _=0: setattr(self, "keep_zoom_on_switch", self.cb_keep_zoom.isChecked()))
        bar_zoom.addWidget(self.cb_keep_zoom)
        bar_zoom.addStretch(1)
        self.lbl_zoom = CaptionLabel("适配", self)
        self.lbl_zoom.setMinimumWidth(42)
        self.lbl_zoom.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        bar_zoom.addWidget(self.lbl_zoom)
        for txt, z in (("适配", 1.0), ("2x", 2.0), ("4x", 4.0)):
            b = PushButton(txt, self)
            b.setFixedHeight(26)
            b.setMinimumWidth(40 if txt != "适配" else 52)
            b.setFocusPolicy(Qt.NoFocus)
            b.clicked.connect(lambda _=False, val=z: self.set_zoom(val))
            bar_zoom.addWidget(b)
        lay.addLayout(bar_zoom)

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
        self._poll.setInterval(30)
        self._poll.timeout.connect(self._drain_loaded)

    def _swap_sides(self):
        if callable(self._custom_swap_cb) and self._custom_swap_cb():
            return
        li = self.cb_left.currentIndex()
        ri = self.cb_right.currentIndex()
        if li < 0 or ri < 0 or li == ri:
            return
        self.cb_left.blockSignals(True)
        self.cb_right.blockSignals(True)
        self.cb_left.setCurrentIndex(ri)
        self.cb_right.setCurrentIndex(li)
        self.cb_left.blockSignals(False)
        self.cb_right.blockSignals(False)
        self.cb_left.currentIndexChanged.emit(ri)

    def _ensure_polling(self):
        if not self._stopped and not self._poll.isActive():
            self._poll.start()

    @staticmethod
    def _file_sig(path_str: str) -> tuple[int, float] | None:
        try:
            st = Path(path_str).stat()
            return int(st.st_size), float(st.st_mtime)
        except OSError:
            return None

    def _worker_loop(self):
        while True:
            with self._cond:
                while not self._hi_q and not self._lo_q and not self._stopped:
                    self._cond.wait(timeout=0.5)
                if self._stopped:
                    return
                if self._hi_q:
                    gen, side, p_str, is_prefetch, full_res = self._hi_q.pop()
                    self._queued_hi.discard((p_str, full_res))
                elif self._lo_q:
                    gen, side, p_str, is_prefetch, full_res = self._lo_q.popleft()
                    self._queued_lo.discard(p_str)
                else:
                    continue
                if not is_prefetch and gen != self._req_gen:
                    continue
                key_dec = (p_str, full_res)
                if key_dec in self._decoding:
                    continue
                self._decoding.add(key_dec)
            try:
                sig = self._file_sig(p_str)
                cap = self._FULL_MAX_DIM if full_res else self._PREVIEW_MAX_DIM
                im, orig_sz = af.load_display_image(Path(p_str), cap)
                orig_long = max(int(orig_sz[0]), int(orig_sz[1])) if orig_sz else max(im.width, im.height)
                # 复用内部 C 连续 RGB 数组免除整图 im.tobytes() 拷贝，在后台完成 RGB888 -> RGB32
                rgb_arr = getattr(im, "_rgb_arr", None)
                if rgb_arr is not None and rgb_arr.flags["C_CONTIGUOUS"] and rgb_arr.shape[:2] == (im.height, im.width):
                    qimg = QImage(rgb_arr.data, im.width, im.height, int(rgb_arr.strides[0]), QImage.Format_RGB888).convertToFormat(QImage.Format_RGB32)
                else:
                    buf = im.tobytes()
                    qimg = QImage(buf, im.width, im.height, im.width * 3, QImage.Format_RGB888).convertToFormat(QImage.Format_RGB32)
                if not self._stopped:
                    self._result_q.put((gen, side, p_str, qimg, orig_long, "", is_prefetch, full_res, sig))
            except Exception as exc:
                if not self._stopped:
                    self._result_q.put((gen, side, p_str, None, 0, str(exc), is_prefetch, full_res, None))
            finally:
                with self._lock:
                    self._decoding.discard((p_str, full_res))

    def clear_cache(self):
        self._pix_cache.clear()
        self._pix_meta.clear()
        self._pix_bytes_total = 0
        self._full_cache.clear()
        self._full_meta.clear()
        self._full_bytes_total = 0
        self._full_loaded.clear()
        self._full_requested.clear()

    def stop(self):
        with self._cond:
            self._stopped = True
            self._hi_q.clear()
            self._lo_q.clear()
            self._queued_hi.clear()
            self._queued_lo.clear()
            self._cond.notify_all()
        while not self._result_q.empty():
            try:
                self._result_q.get_nowait()
            except queue.Empty:
                break
        self.clear_cache()
        self._poll.stop()

    def _clamp_unified(self, nx: float, ny: float, zoom: float | None = None) -> tuple[float, float]:
        """双侧统一边界钳位：单侧未超出视口的轴不锁死另一侧，彻底解决异画幅图 2x 后无法平移的问题。"""
        z = self.zoom if zoom is None else zoom
        x_cands: list[float] = []
        y_cands: list[float] = []
        for pane in (self.pane_left, self.pane_right):
            if pane._pix is None or pane._pix.isNull():
                continue
            img_rect, dw, dh = pane._img_draw_metrics(z)
            px, py = pane._clamp_center(nx, ny, z)
            if dw > img_rect.width() + 0.5:
                x_cands.append(px)
            if dh > img_rect.height() + 0.5:
                y_cands.append(py)
        if not x_cands:
            cx = 0.5
        elif len(x_cands) == 1:
            cx = x_cands[0]
        else:
            # 取更宽允许范围（更远离 0.5 者）以允许较宽/较高一侧完整平移，paintEvent 各侧独立钳位不露黑边
            cx = x_cands[0] if abs(x_cands[0] - 0.5) >= abs(x_cands[1] - 0.5) else x_cands[1]
        if not y_cands:
            cy = 0.5
        elif len(y_cands) == 1:
            cy = y_cands[0]
        else:
            cy = y_cands[0] if abs(y_cands[0] - 0.5) >= abs(y_cands[1] - 0.5) else y_cands[1]
        return cx, cy

    def _put_full_cache(self, path: str, pix: QPixmap, sig: tuple[int, float] | None):
        if path in self._full_cache:
            self._full_cache.pop(path, None)
            old_m = self._full_meta.pop(path, None)
            if old_m is not None:
                self._full_bytes_total = max(0, self._full_bytes_total - old_m[2])
        nbytes = max(1, pix.width() * pix.height() * 4)
        self._full_cache[path] = pix
        self._full_cache.move_to_end(path)
        sz, mt = sig if sig is not None else (-1, -1.0)
        self._full_meta[path] = (sz, mt, nbytes, time.monotonic())
        self._full_bytes_total += nbytes
        while len(self._full_cache) > self._FULL_CACHE_MAX or (
            len(self._full_cache) > 1 and self._full_bytes_total > self._FULL_CACHE_MAX_BYTES
        ):
            oldest_key, _ = self._full_cache.popitem(last=False)
            om = self._full_meta.pop(oldest_key, None)
            if om is not None:
                self._full_bytes_total = max(0, self._full_bytes_total - om[2])

    def _get_valid_full_cached(self, path: str) -> QPixmap | None:
        pix = self._full_cache.get(path)
        if pix is None or pix.isNull():
            return None
        meta = self._full_meta.get(path)
        if meta is not None and meta[0] >= 0:
            now = time.monotonic()
            if now - meta[3] >= self._STAT_TTL:
                cur_sig = self._file_sig(path)
                if cur_sig is None or cur_sig[0] != meta[0] or cur_sig[1] != meta[1]:
                    self._full_cache.pop(path, None)
                    self._full_meta.pop(path, None)
                    self._full_bytes_total = max(0, self._full_bytes_total - meta[2])
                    return None
                self._full_meta[path] = (meta[0], meta[1], meta[2], now)
        self._full_cache.move_to_end(path)
        return pix

    def _maybe_upgrade_full_res(self):
        """高倍放大（>=1.8x）时按需后台加载 >1800px 原图真实像素，便于核验 4K 原画与 2K 压缩图锐度差异。"""
        if self._stopped or self.zoom < 1.8:
            return
        enqueued = False
        with self._cond:
            gen = self._req_gen
            for side, p_str, pane in (("left", self._left_path, self.pane_left), ("right", self._right_path, self.pane_right)):
                if not p_str or p_str in self._full_loaded or p_str in self._full_requested:
                    continue
                cached_full = self._get_valid_full_cached(p_str)
                if cached_full is not None:
                    self._full_loaded.add(p_str)
                    pane.set_pixmap(cached_full)
                    continue
                meta = self._pix_meta.get(p_str)
                if meta is None or meta[3] <= self._PREVIEW_MAX_DIM:
                    continue
                key = (p_str, True)
                if key in self._decoding or key in self._queued_hi:
                    # 已有后台在解码该原图，标记等待并唤醒轮询即可，避免切图/互换竞态永久丢弃结果
                    self._full_requested.add(p_str)
                    enqueued = True
                    continue
                self._full_requested.add(p_str)
                self._queued_hi.add(key)
                self._hi_q.append((gen, side, p_str, False, True))
                enqueued = True
                self._cond.notify()
        if enqueued:
            self._ensure_polling()

    def set_zoom(self, value: float, *, center: tuple[float, float] | None = None):
        self.zoom = max(1.0, min(6.0, float(value)))
        has_any_pix = (
            (self.pane_left._pix is not None and not self.pane_left._pix.isNull())
            or (self.pane_right._pix is not None and not self.pane_right._pix.isNull())
        )
        if self.zoom <= 1.01:
            self.center_norm = (0.5, 0.5)
        elif not has_any_pix:
            # 切图加载中双侧暂无图像时保留用户既定观察位置，待图像到达后在 _drain_loaded 再按实测尺寸钳位
            if center is not None:
                self.center_norm = (max(0.0, min(1.0, float(center[0]))), max(0.0, min(1.0, float(center[1]))))
        elif center is not None:
            self.center_norm = self._clamp_unified(center[0], center[1], self.zoom)
        else:
            self.center_norm = self._clamp_unified(self.center_norm[0], self.center_norm[1], self.zoom)
        self.lbl_zoom.setText("适配" if self.zoom <= 1.01 else f"{self.zoom:.2g}x")
        self.pane_left.update()
        self.pane_right.update()
        if self.zoom >= 1.8:
            self._maybe_upgrade_full_res()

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

    def _evict_cache_entry(self, path: str):
        self._pix_cache.pop(path, None)
        meta = self._pix_meta.pop(path, None)
        if meta is not None:
            self._pix_bytes_total = max(0, self._pix_bytes_total - meta[2])

    def _put_cache(self, path: str, pix: QPixmap, sig: tuple[int, float] | None, orig_long: int = 0):
        if path in self._pix_cache:
            self._evict_cache_entry(path)
        nbytes = max(1, pix.width() * pix.height() * 4)
        self._pix_cache[path] = pix
        self._pix_cache.move_to_end(path)
        sz, mt = sig if sig is not None else (-1, -1.0)
        self._pix_meta[path] = (sz, mt, nbytes, int(orig_long), time.monotonic())
        self._pix_bytes_total += nbytes
        while len(self._pix_cache) > self._CACHE_MAX or (
            len(self._pix_cache) > 2 and self._pix_bytes_total > self._CACHE_MAX_BYTES
        ):
            oldest_key, _ = self._pix_cache.popitem(last=False)
            meta = self._pix_meta.pop(oldest_key, None)
            if meta is not None:
                self._pix_bytes_total = max(0, self._pix_bytes_total - meta[2])

    def _get_valid_cached(self, path: str) -> QPixmap | None:
        pix = self._pix_cache.get(path)
        if pix is None or pix.isNull():
            return None
        meta = self._pix_meta.get(path)
        if meta is not None and meta[0] >= 0:
            now = time.monotonic()
            if now - meta[4] >= self._STAT_TTL:
                cur_sig = self._file_sig(path)
                if cur_sig is None or cur_sig[0] != meta[0] or cur_sig[1] != meta[1]:
                    self._evict_cache_entry(path)
                    return None
                self._pix_meta[path] = (meta[0], meta[1], meta[2], meta[3], now)
        self._pix_cache.move_to_end(path)
        return pix

    def preload_paths(self, paths: list[str]):
        if self._stopped or not paths:
            return
        enqueued = False
        with self._cond:
            for p_str in paths:
                if (not p_str or p_str in self._pix_cache
                        or p_str in self._queued_lo
                        or (p_str, False) in self._queued_hi
                        or (p_str, False) in self._decoding):
                    continue
                if len(self._lo_q) >= 8:
                    _, _, old_p, _, _ = self._lo_q.popleft()
                    self._queued_lo.discard(old_p)
                self._queued_lo.add(p_str)
                self._lo_q.append((0, "", p_str, True, False))
                enqueued = True
                self._cond.notify()
        if enqueued:
            self._ensure_polling()

    def load_pair(self, left_path: str, right_path: str):
        self._left_path = left_path
        self._right_path = right_path
        self._full_loaded.clear()
        self._full_requested.clear()
        with self._cond:
            self._req_gen += 1
            gen = self._req_gen
            self._hi_q.clear()
            self._queued_hi.clear()
        if not self.keep_zoom_on_switch:
            self.set_zoom(1.0)

        queued_paths: set[str] = set()
        enqueued = False
        both_empty = (not left_path) and (not right_path)
        want_full_direct = bool(self.keep_zoom_on_switch and self.zoom >= 1.8)
        for side, p_str, pane in (("left", left_path, self.pane_left), ("right", right_path, self.pane_right)):
            if not p_str:
                pane.set_pixmap(None, "暂无可对比的共有图片" if both_empty else "该文件夹缺失此画面")
                continue
            if want_full_direct:
                cached_full = self._get_valid_full_cached(p_str)
                if cached_full is not None:
                    self._full_loaded.add(p_str)
                    pane.set_pixmap(cached_full)
                    continue
            cached = self._get_valid_cached(p_str)
            if cached is not None:
                pane.set_pixmap(cached)
                continue
            pane.set_loading(True)
            if p_str in queued_paths:
                continue
            queued_paths.add(p_str)
            use_full = want_full_direct
            key_hi = (p_str, use_full)
            with self._cond:
                if key_hi in self._decoding:
                    # 后台线程正在解码此路径（可能来自预加载或前一代次），无需重复投递，唤醒轮询等待结果即可
                    if use_full:
                        self._full_requested.add(p_str)
                    enqueued = True
                    continue
                if not use_full and p_str in self._queued_lo:
                    self._lo_q = deque(item for item in self._lo_q if item[2] != p_str)
                    self._queued_lo.discard(p_str)
                if use_full:
                    self._full_requested.add(p_str)
                self._queued_hi.add(key_hi)
                self._hi_q.append((gen, side, p_str, False, use_full))
                enqueued = True
                self._cond.notify()
        if self.keep_zoom_on_switch:
            self.set_zoom(self.zoom, center=self.center_norm)
        if enqueued:
            self._ensure_polling()

    def _drain_loaded(self):
        prefetch_processed = 0
        reclamp_needed = False
        while True:
            try:
                gen, side, p_str, qimg, orig_long, err, is_prefetch, full_res, sig = self._result_q.get_nowait()
            except queue.Empty:
                break
            if self._stopped:
                continue
            pix = QPixmap.fromImage(qimg) if qimg is not None else None
            if pix is not None and pix.isNull():
                pix = None
            if pix is not None and not full_res:
                self._put_cache(p_str, pix, sig, orig_long=orig_long)
            if full_res:
                self._full_requested.discard(p_str)
                if pix is not None:
                    self._put_full_cache(p_str, pix, sig)
                    # 不论来自当前代次还是切图/互换前已启动的同路径解码，只要仍是当前窗格且处于高倍态即刻升级
                    if (p_str == self._left_path or p_str == self._right_path) and (gen == self._req_gen or self.zoom >= 1.8):
                        self._full_loaded.add(p_str)
                        if p_str == self._left_path:
                            self.pane_left.set_pixmap(pix)
                            reclamp_needed = True
                        if p_str == self._right_path:
                            self.pane_right.set_pixmap(pix)
                            reclamp_needed = True
                else:
                    # 保持缩放直解原图失败时，及时解除加载态并反馈错误
                    if p_str == self._left_path and self.pane_left._loading:
                        self.pane_left.set_pixmap(None, err or "无法加载高清原图")
                    if p_str == self._right_path and self.pane_right._loading:
                        self.pane_right.set_pixmap(None, err or "无法加载高清原图")
                continue
            # 无论来自当前代次、上一代次并发复用还是预加载，只要仍是当前窗格正在等待的路径，立即回填并解除加载态
            matched_cur = False
            if p_str == self._left_path and (gen == self._req_gen or self.pane_left._loading):
                if pix is not None:
                    self.pane_left.set_pixmap(pix)
                    reclamp_needed = True
                    matched_cur = True
                elif gen == self._req_gen or (
                    (p_str, False) not in self._decoding and (p_str, False) not in self._queued_hi
                ):
                    self.pane_left.set_pixmap(None, err or "无法加载图片")
                    matched_cur = True
            if p_str == self._right_path and (gen == self._req_gen or self.pane_right._loading):
                if pix is not None:
                    self.pane_right.set_pixmap(pix)
                    reclamp_needed = True
                    matched_cur = True
                elif gen == self._req_gen or (
                    (p_str, False) not in self._decoding and (p_str, False) not in self._queued_hi
                ):
                    self.pane_right.set_pixmap(None, err or "无法加载图片")
                    matched_cur = True
            if is_prefetch and not matched_cur:
                prefetch_processed += 1
                if prefetch_processed >= 1 and not (self.pane_left._loading or self.pane_right._loading):
                    break
        if reclamp_needed:
            if self.zoom > 1.01:
                self.center_norm = self._clamp_unified(self.center_norm[0], self.center_norm[1], self.zoom)
                self.pane_left.update()
                self.pane_right.update()
            if self.zoom >= 1.8:
                self._maybe_upgrade_full_res()
        with self._lock:
            idle = (not self._decoding and not self._hi_q and not self._lo_q and self._result_q.empty())
        if idle and self._poll.isActive():
            self._poll.stop()


class FolderCompareDialog(WorkbenchDialog):
    """多文件夹图片画质与内容对比窗口（Apple 液态玻璃风格）。"""

    def __init__(self, app, initial_dirs: list[str] | None = None):
        super().__init__(app)
        self.app = app
        self.resizable = True
        self.use_outer_scroll = False
        self.preferred_width = 1160
        self.preferred_height = 780
        self.min_width = 880
        self.min_height = 600
        self.setAcceptDrops(True)

        self._folders: list[str] = []
        self._report: fc.CompareReport | None = None
        self._keep_checks: dict[int, CheckBox] = {}
        self._event_q: queue.Queue = queue.Queue()
        self._cancel = threading.Event()
        self._running = False
        self._run_gen = 0
        self._disposing = False
        self._copying = False
        self._exporting = False
        self._cleaned_up = False
        self._warnings_expanded = False
        # src_path -> list[(target_folder_idx, target_folder_name)]，支持精确校验目标是否仍在保留集合中
        self._copied_unique_map: dict[str, list[tuple[int, str]]] = {}
        self._chip_remove_btns: list[QPushButton] = []
        self._pk_filtered: list[fc.MatchedGroup] = []
        self._unique_rows: list[tuple[str, object]] = []
        self._pk_pair_indices: tuple[int, int] = (0, 1)
        self._dup_preview_pair: tuple[fc.ImageRecord, fc.ImageRecord, float] | None = None
        self._syncing_pair_combo = False
        self._opts_dirty = False
        self._init_done = False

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
        self._chips_scroll.setFixedHeight(42)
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
        self.cb_sens.currentIndexChanged.connect(lambda _=0: self._mark_options_dirty())
        opt_row.addWidget(self.cb_sens)

        opt_row.addWidget(CaptionLabel("评估模式", cfg_card))
        self.cb_mode = ComboBox(cfg_card)
        self.cb_mode.addItems(["全量精算（严谨）", "超大集抽样（快）"])
        self.cb_mode.setFixedHeight(30)
        self.cb_mode.setMinimumWidth(134)
        self.cb_mode.currentIndexChanged.connect(lambda _=0: self._mark_options_dirty())
        opt_row.addWidget(self.cb_mode)

        self.cb_ads = CheckBox("统计疑似广告", cfg_card)
        self.cb_ads.setChecked(True)
        self.cb_qr_ads = CheckBox("含二维码", cfg_card)
        self.cb_qr_ads.setChecked(False)
        self.cb_qr_ads.setToolTip("统计疑似广告时同时解码二维码链接（更全面但略慢）")
        self.cb_ads.stateChanged.connect(self._on_ads_opt_changed)
        self.cb_qr_ads.stateChanged.connect(lambda _=0: self._mark_options_dirty())
        opt_row.addWidget(self.cb_ads)
        opt_row.addWidget(self.cb_qr_ads)
        self.lbl_opts_dirty = QLabel("参数已调整，重新对比后生效", cfg_card)
        self.lbl_opts_dirty.hide()
        opt_row.addWidget(self.lbl_opts_dirty)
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
        self.warn_scroll = QScrollArea(self.summary_card)
        self.warn_scroll.setWidgetResizable(True)
        self.warn_scroll.setFrameShape(QScrollArea.NoFrame)
        self.warn_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.warn_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.warn_container = QWidget(self.warn_scroll)
        self.warn_lay = QVBoxLayout(self.warn_container)
        self.warn_lay.setContentsMargins(0, 2, 0, 0)
        self.warn_lay.setSpacing(4)
        self.warn_scroll.setWidget(self.warn_container)
        self.warn_scroll.hide()
        sl.addWidget(self.warn_scroll)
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
        self.btn_execute._custom_primary_style = True
        self.btn_execute.setFixedHeight(32)
        self.btn_execute.setMinimumWidth(116)
        self.btn_execute.setEnabled(False)
        self.btn_execute.setFocusPolicy(Qt.NoFocus)
        self.btn_execute.clicked.connect(self._execute_decision)
        self.footer_bar_inner.addWidget(self.btn_execute)

        self.yesButton.hide()
        self.cancelButton.setText("关闭")
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(80)
        self._poll_timer.timeout.connect(self._poll_events)

        style_dialog(self)
        # style_dialog 后将决策栏固定插入内容区与 footer 之间，避免随表格滚动或被裁切
        # （resizable=True 已由 style_dialog 统一创建原生 dialogMax 按钮，不再重复创建）
        self.vBoxLayout.insertWidget(self.vBoxLayout.indexOf(self.footer), self.decision_bar)

        if initial_dirs:
            self.add_folders(initial_dirs, silent=True)
        else:
            self._rebuild_chips()

        self._init_done = True
        self._in_theme_refresh = False
        self._last_theme_key = None
        refresh_dialog_theme(self)

    def _on_ads_opt_changed(self, _state=0):
        self.cb_qr_ads.setEnabled(self.cb_ads.isChecked())
        self._mark_options_dirty()

    def _mark_options_dirty(self):
        if self._report is not None and not self._running:
            self._opts_dirty = True
            self.lbl_opts_dirty.show()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and hasattr(self, "decision_bar"):
            self.decision_bar.setProperty("maximized", "true" if self.isMaximized() else "false")
            st = self.decision_bar.style()
            if st is not None:
                st.unpolish(self.decision_bar)
                st.polish(self.decision_bar)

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
        t.verticalHeader().setDefaultSectionSize(38)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.SingleSelection)
        t.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        t.setWordWrap(False)
        t.horizontalHeader().setStretchLastSection(False)
        t.horizontalHeader().setMinimumSectionSize(44)
        for col, w in (
            (0, 52), (1, 94), (2, 160), (3, 76), (4, 86), (5, 92),
            (6, 100), (7, 76), (8, 76), (9, 126), (10, 64), (11, 148),
        ):
            t.horizontalHeader().setSectionResizeMode(col, QHeaderView.Interactive)
            t.setColumnWidth(col, w)
        t.setMinimumHeight(140)
        t.itemSelectionChanged.connect(self._refresh_folder_detail_card)
        t.cellDoubleClicked.connect(self._open_overview_folder)
        t.setContextMenuPolicy(Qt.CustomContextMenu)
        t.customContextMenuRequested.connect(self._on_overview_context_menu)
        self.overview_table = t
        lay.addWidget(t, 1)

        # 选中文件夹的四维分项详情卡片
        detail_card = _GlassCardFrame(page, radius=11.0)
        dl = QVBoxLayout(detail_card)
        dl.setContentsMargins(14, 10, 14, 12)
        dl.setSpacing(7)
        top_r = QHBoxLayout()
        self.lbl_ov_title = QLabel("在上方表格选中任意文件夹查看四维评分明细与分位数", detail_card)
        self.lbl_ov_title.setStyleSheet("font-size:13px;font-weight:600;")
        self.lbl_ov_title.setWordWrap(False)
        self.lbl_ov_title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self._ov_title_full = self.lbl_ov_title.text()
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

        self.lbl_ov_meta = QLabel("", detail_card)
        self.lbl_ov_meta.setObjectName("mutedText")
        self.lbl_ov_meta.setWordWrap(True)
        self.lbl_ov_meta.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Minimum)
        self.lbl_ov_meta.setStyleSheet("font-size:11px;line-height:1.4;")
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
        left.setMinimumWidth(276)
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
        self.pk_table.setHorizontalHeaderLabels(["组", "相似度", "胜出 / 标注", "分差"])
        self.pk_table.verticalHeader().hide()
        self.pk_table.verticalHeader().setDefaultSectionSize(32)
        self.pk_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.pk_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.pk_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.pk_table.setMinimumWidth(270)
        self.pk_table.horizontalHeader().setMinimumSectionSize(44)
        self.pk_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.pk_table.setColumnWidth(0, 56)
        self.pk_table.setColumnWidth(1, 80)
        self.pk_table.setColumnWidth(3, 66)
        self.pk_table.itemSelectionChanged.connect(self._on_pk_selected)
        self.pk_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.pk_table.customContextMenuRequested.connect(self._on_pk_context_menu)
        ll.addWidget(self.pk_table, 1)
        self.lbl_pk_hint = CaptionLabel("快捷键：0/1/2/4 缩放 · [/] 或 PgUp/PgDn 切组", left)
        self.lbl_pk_hint.setWordWrap(True)
        ll.addWidget(self.lbl_pk_hint)

        self.pk_canvas = SyncCompareCanvas(splitter)
        self.pk_canvas._custom_swap_cb = self._swap_dup_preview_if_active
        self.pk_canvas.cb_left.currentIndexChanged.connect(self._on_pk_combo_changed)
        self.pk_canvas.cb_right.currentIndexChanged.connect(self._on_pk_combo_changed)
        splitter.setSizes([324, 760])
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
        self._uniq_search_timer = QTimer(self)
        self._uniq_search_timer.setSingleShot(True)
        self._uniq_search_timer.setInterval(180)
        self._uniq_search_timer.timeout.connect(self._populate_unique_table)
        self.uniq_search.textChanged.connect(lambda _="": self._uniq_search_timer.start())
        self.uniq_search.returnPressed.connect(self._on_uniq_search_instant)
        self.uniq_search.clearSignal.connect(self._on_uniq_search_instant)
        bar.addWidget(self.uniq_search, 1)

        self.cb_preserve_sub = CheckBox("保留子目录", page)
        self.cb_preserve_sub.setToolTip("补全复制时保留原相对子目录层级，避免不同子目录同名冲突")
        self.cb_preserve_sub.setChecked(True)
        bar.addWidget(self.cb_preserve_sub)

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
        t.verticalHeader().setDefaultSectionSize(32)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.ExtendedSelection)
        t.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        t.setWordWrap(False)
        t.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        t.setColumnWidth(0, 148)
        t.setColumnWidth(1, 180)
        t.setColumnWidth(2, 168)
        t.setColumnWidth(3, 74)
        t.setColumnWidth(4, 165)
        t.itemSelectionChanged.connect(self._sync_copy_unique_btn)
        t.cellDoubleClicked.connect(self._open_unique_item)
        t.setContextMenuPolicy(Qt.CustomContextMenu)
        t.customContextMenuRequested.connect(self._on_unique_context_menu)
        self.unique_table = t
        lay.addWidget(t, 1)
        self.lbl_unique_empty = CaptionLabel("", page)
        self.lbl_unique_empty.setAlignment(Qt.AlignCenter)
        self.lbl_unique_empty.setFixedHeight(28)
        self.lbl_unique_empty.hide()
        lay.addWidget(self.lbl_unique_empty)
        return page

    # ---------- 目录管理 ----------
    def _is_busy(self) -> bool:
        return bool(self._running or self._disposing or self._copying or self._exporting)

    def _on_uniq_search_instant(self, *_args):
        self._uniq_search_timer.stop()
        self._populate_unique_table()

    def dragEnterEvent(self, event):
        if not self._is_busy() and event.mimeData() is not None and event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if not self._is_busy() and event.mimeData() is not None and event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        if self._is_busy():
            event.ignore()
            return
        dirs = af.collect_dirs(event.mimeData())
        if dirs:
            self.add_folders(dirs)
            event.acceptProposedAction()
        else:
            self.show_toast("请拖入文件夹（不支持直接拖入单个图片文件）", "warn")
            event.ignore()

    def add_folders(self, dirs: list[str], *, silent: bool = False):
        if self._is_busy():
            return
        added = 0
        dup_cnt = 0
        nested_skips: list[str] = []
        for d in dirs:
            if not d:
                continue
            p = Path(os.path.abspath(str(d)))
            if not p.is_dir():
                continue
            norm = af._norm_root(p)
            conflict = fc.find_nested_folder_conflict(self._folders, norm)
            if conflict is not None:
                ex_dir, kind = conflict
                if kind == "same":
                    dup_cnt += 1
                else:
                    nested_skips.append(f"{Path(norm).name} 与 {Path(ex_dir).name}")
                continue
            self._folders.append(norm)
            added += 1
        invalidated = False
        if added and self._report is not None:
            self._report = None
            self._keep_checks.clear()
            self._copied_unique_map.clear()
            self._clear_report_views()
            invalidated = True
        self._rebuild_chips()
        if not silent:
            if nested_skips:
                extra = f" 等 {len(nested_skips)} 项" if len(nested_skips) > 1 else ""
                note = "；其余目录已更新，请重新对比" if invalidated else ""
                self.show_toast(f"已忽略父子包含关系的目录：{nested_skips[0]}{extra}{note}", "warn")
            elif invalidated:
                self.show_toast("对比目录已变更，请重新点击「开始对比」", "warn")
            elif added:
                self.show_toast(f"已添加 {added} 个对比文件夹（共 {len(self._folders)} 个）", "ok")
            elif dup_cnt:
                self.show_toast("所选文件夹已在对比列表中", "warn")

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
        if self._is_busy():
            return
        self._folders.clear()
        self._report = None
        self._keep_checks.clear()
        self._copied_unique_map.clear()
        self._rebuild_chips()
        self._clear_report_views()

    def _remove_dir(self, path_str: str):
        if self._is_busy():
            return
        key = os.path.normcase(af._norm_root(path_str))
        before = len(self._folders)
        self._folders = [p for p in self._folders if os.path.normcase(af._norm_root(p)) != key]
        if len(self._folders) < before and self._report is not None:
            self._report = None
            self._keep_checks.clear()
            self._copied_unique_map.clear()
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
        busy = self._running or self._disposing or self._copying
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
                cl.setContentsMargins(8, 3, 4, 3)
                cl.setSpacing(5)
                dot = QLabel(tag, chip)
                dot.setStyleSheet(f"color:#fff;background:{col};border-radius:4px;padding:0 5px;font-size:10px;font-weight:700;border:none;")
                raw_name = Path(p_str).name or p_str
                fm_chip = QFontMetrics(self.font())
                disp_name = fm_chip.elidedText(raw_name, Qt.ElideMiddle, 170)
                name_btn = QPushButton(disp_name, chip)
                name_btn.setMaximumWidth(182)
                name_btn.setCursor(Qt.PointingHandCursor)
                name_btn.setFocusPolicy(Qt.NoFocus)
                name_btn.setToolTip(f"{p_str}\n点击在资源管理器中打开")
                name_btn.setStyleSheet(
                    f"QPushButton {{ color:{CDST.c(dark, CDSTT.text)};background:transparent;border:none;font-size:12px;padding:0; }}"
                    f"QPushButton:hover {{ color:{CDST.c(dark, CDSTT.clay)}; }}"
                )
                name_btn.clicked.connect(lambda _=False, target=p_str: _reveal_path(target, toast_cb=self.show_toast))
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
                cl.addWidget(name_btn)
                cl.addWidget(btn_x)
                self._chips_lay.addWidget(chip)
            self._chips_lay.addStretch(1)
        self.btn_run.setEnabled(len(self._folders) >= 2 and not busy)

    def _clear_report_views(self):
        self._opts_dirty = False
        self._dup_preview_pair = None
        self._keep_checks.clear()
        self._copied_unique_map.clear()
        if hasattr(self, "lbl_opts_dirty"):
            self.lbl_opts_dirty.hide()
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
        if hasattr(self, "lbl_unique_empty"):
            self.lbl_unique_empty.hide()
        self.tabs.set_label(1, "逐图画质 PK (0)")
        self.tabs.set_label(2, "独有 / 异常图 (0)")
        self.btn_export_rep.setEnabled(False)
        self.btn_execute.setEnabled(False)
        self.lbl_decision.setText("尚未生成对比报告")
        self._ov_title_full = "在上方表格选中任意文件夹查看四维评分明细与分位数"
        self.lbl_ov_title.setText(self._ov_title_full)
        self.lbl_ov_title.setToolTip("")
        self.lbl_ov_meta.setText("")
        self.btn_ov_open.setEnabled(False)
        if hasattr(self, "pk_canvas"):
            self.pk_canvas.load_pair("", "")
            self.pk_canvas.clear_cache()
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
        if hasattr(self, "warn_scroll"):
            self.warn_scroll.hide()
        else:
            self.warn_container.hide()

    def _ensure_poll_timer(self):
        if not self._cleaned_up and not self._poll_timer.isActive():
            self._poll_timer.start()

    # ---------- 执行对比 ----------
    def start_compare(self):
        if self._running or self._disposing or self._copying:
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
        self._opts_dirty = False
        self.lbl_opts_dirty.hide()
        self._copied_unique_map.clear()
        self._warnings_expanded = False
        self.pk_canvas.clear_cache()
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
        if cache is None and hasattr(self.app, "_cache"):
            try:
                cache = af.Cache(af.CACHE_PATH)
                self.app._cache = cache
            except Exception:
                cache = None
        cancel_ev = self._cancel
        self._ensure_poll_timer()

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
        self.btn_cancel_run.setVisible(self._running)
        self.btn_cancel_run.setEnabled(self._running)
        for b in (self.btn_add_dir, self.btn_from_main, self.btn_clear_dirs,
                  self.cb_sens, self.cb_mode, self.cb_ads, self.cb_qr_ads,
                  self.btn_export_rep, self.btn_execute, self.cb_dispose_mode,
                  getattr(self, "uniq_search", None), getattr(self, "cb_preserve_sub", None)):
            if b is not None:
                b.setEnabled(not busy)
        for bx in getattr(self, "_chip_remove_btns", ()):
            try:
                bx.setEnabled(not busy)
            except RuntimeError:
                pass
        for cb in list(self._keep_checks.values()):
            try:
                cb.setEnabled(not busy)
            except RuntimeError:
                pass
        if not busy:
            self.cb_qr_ads.setEnabled(self.cb_ads.isChecked())
            self.btn_export_rep.setEnabled(self._report is not None)
            self._update_decision_bar()
            self._sync_copy_unique_btn()
        else:
            self.btn_copy_unique.setEnabled(False)

    def _show_deferred_dialogs(self, dialogs: list[tuple[str, str]]):
        if self._cleaned_up or not dialogs:
            return
        for title, body in dialogs:
            if self._cleaned_up:
                return
            try:
                self.app._info(title, body)
            except RuntimeError:
                return

    def _poll_events(self):
        if self._cleaned_up:
            if hasattr(self, "_poll_timer"):
                self._poll_timer.stop()
            return
        latest_progress = None
        pending_dialogs: list[tuple[str, str]] = []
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
                        latest_progress = payload[1:]
                        continue
                    payload = payload[1]
                else:
                    continue
            if kind == "done":
                latest_progress = None
                self._running = False
                self.prog_wrap.hide()
                self._set_busy_ui(False)
                self._render_report(payload)
            elif kind == "cancelled":
                latest_progress = None
                self._running = False
                self.prog_wrap.hide()
                self._set_busy_ui(False)
                self.show_toast("对比已取消", "warn")
            elif kind == "error":
                latest_progress = None
                self._running = False
                self.prog_wrap.hide()
                self._set_busy_ui(False)
                pending_dialogs.append(("对比失败", payload))
            elif kind == "exported":
                self._exporting = False
                self._set_busy_ui(self._is_busy())
                ok_flag, msg_txt = payload
                if ok_flag:
                    self.show_toast(msg_txt, "ok")
                else:
                    pending_dialogs.append(("导出报告失败", msg_txt))
            elif kind == "copied_unique":
                self._copying = False
                copied, errs, target_fi, target_name, copied_paths = payload
                copied_set = set(copied_paths)
                for sp in copied_paths:
                    slots = self._copied_unique_map.setdefault(sp, [])
                    if not any(fi_s == target_fi for fi_s, _ in slots):
                        slots.append((target_fi, target_name))
                self._set_busy_ui(self._is_busy())
                # 局部刷新已复制行的状态与颜色，避免万级表格整表销毁重建
                if copied_set and self.cb_uniq_kind.currentIndex() == 0:
                    dark_now = isDarkTheme()
                    ok_brush = GE.parse_color(CDST.c(dark_now, CDSTT.ok))
                    t_u = self.unique_table
                    for row_i, (_, pl_obj) in enumerate(self._unique_rows):
                        if row_i >= t_u.rowCount():
                            break
                        if not isinstance(pl_obj, tuple) and pl_obj.path in copied_set:
                            it_st = t_u.item(row_i, 4)
                            if it_st is not None:
                                names_s = "、".join(nm for _, nm in (self._copied_unique_map.get(pl_obj.path) or ()))
                                txt_st = f"已补全至「{names_s}」"
                                it_st.setText(txt_st)
                                it_st.setToolTip(txt_st)
                                it_st.setForeground(ok_brush)
                msg = f"已补全复制 {copied} 张图片到「{target_name}」" + (f"，{len(errs)} 张失败" if errs else "")
                self.show_toast(msg, "ok" if not errs else "warn")
                if errs:
                    pending_dialogs.append(("复制结果", msg + "\n" + "\n".join(errs[:5])))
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
                if ok_dirs:
                    ok_norms = [af._norm_root(p) for p in ok_dirs]
                    ok_keys = {os.path.normcase(p) for p in ok_norms}
                    self._folders = [p for p in self._folders if os.path.normcase(af._norm_root(p)) not in ok_keys]
                    # 同步清理主工作台：保持 app.checked 与 app.model.checked 共享引用并完整清理索引/相似组/大图
                    if hasattr(self.app, "_roots"):
                        removed_main = [
                            r for r in list(self.app._roots)
                            if any(af._path_is_within(af._norm_root(r), od) for od in ok_norms)
                        ]
                        if removed_main:
                            rm_set = {os.path.normcase(af._norm_root(r)) for r in removed_main}
                            self.app._roots = [r for r in self.app._roots if os.path.normcase(af._norm_root(r)) not in rm_set]
                        if hasattr(self.app, "_prune_removed_roots"):
                            self.app._prune_removed_roots(ok_norms)
                        # 若主扫描根是已处置目录的父目录，主动清理该已删子目录下的幽灵结果项
                        if hasattr(self.app, "items") and self.app.items:
                            removed_items = [
                                it["path"] for it in self.app.items
                                if any(af._path_is_within(it["path"], od) for od in ok_norms)
                            ]
                            if removed_items:
                                if hasattr(self.app, "prune_deleted_paths"):
                                    self.app.prune_deleted_paths(removed_items)
                                else:
                                    rm_keys = {os.path.normcase(p) for p in removed_items}
                                    self.app.items = [it for it in self.app.items if os.path.normcase(it["path"]) not in rm_keys]
                                    if hasattr(self.app, "_rebuild_item_index"):
                                        self.app._rebuild_item_index()
                                    if hasattr(self.app, "model") and hasattr(self.app.model, "checked"):
                                        for p in list(self.app.model.checked):
                                            if os.path.normcase(p) in rm_keys:
                                                self.app.model.checked.discard(p)
                                        self.app.checked = self.app.model.checked
                                    if hasattr(self.app, "thumbs"):
                                        self.app.thumbs.invalidate(removed_items)
                                    for p in removed_items:
                                        if hasattr(self.app, "_stat_cache"):
                                            self.app._stat_cache.pop(p, None)
                                        if hasattr(self.app, "_dim_cache"):
                                            self.app._dim_cache.pop(p, None)
                                    if hasattr(self.app, "_exit_selected_only_if_empty"):
                                        self.app._exit_selected_only_if_empty()
                                    if hasattr(self.app, "_apply_similar"):
                                        self.app._apply_similar(getattr(self.app, "similar_groups", []), update_status=False)
                        if hasattr(self.app, "folder_bar"):
                            self.app.folder_bar.rebuild()
                        if hasattr(self.app, "refresh"):
                            self.app.refresh()
                        if hasattr(self.app, "_reload_reason_filter"):
                            self.app._reload_reason_filter()
                    if self._report is not None:
                        self._report = None
                        self._clear_report_views()
                    self._rebuild_chips()
                self._set_busy_ui(self._is_busy())
                msg = f"已处置 {done_n} 个文件夹" + (f"，{len(errors)} 个失败" if errors else "")
                self.show_toast(msg, "ok" if not errors else "warn")
                if errors:
                    pending_dialogs.append(("保留决策执行结果", msg + "\n" + "\n".join(errors[:6])))
                self._update_decision_bar()
        if latest_progress is not None and self._running:
            stage, done, total = latest_progress
            pct = int(round(done * 100 / max(1, total)))
            self.prog_bar.setValue(max(0, min(100, pct)))
            self.lbl_prog.setText(f"{stage}（{done}/{total}）")
        if not self._running and not self._disposing and not self._copying and not self._exporting and self._event_q.empty():
            self._poll_timer.stop()
        if pending_dialogs and not self._cleaned_up:
            QTimer.singleShot(0, lambda dlgs=pending_dialogs: self._show_deferred_dialogs(dlgs))

    def _render_warnings(self):
        self._clear_warnings()
        if self._report is None or not self._report.warnings:
            return
        dark = isDarkTheme()
        warns = self._report.warnings
        max_show = len(warns) if self._warnings_expanded else 2
        for w in warns[:max_show]:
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
        if len(warns) > 2:
            toggle_txt = "收起多余风险提示" if self._warnings_expanded else f"展开查看全部 {len(warns)} 条风险提示"
            btn_tog = QPushButton(toggle_txt, self.warn_container)
            btn_tog.setCursor(Qt.PointingHandCursor)
            btn_tog.setFocusPolicy(Qt.NoFocus)
            btn_tog.setFixedHeight(22)
            accent = CDST.c(dark, CDSTT.clay)
            btn_tog.setStyleSheet(
                f"QPushButton {{ background:transparent; border:none; color:{accent};"
                f" font-size:11px; font-weight:600; text-align:left; padding:0 2px; }}"
                f"QPushButton:hover {{ text-decoration:underline; }}"
            )
            btn_tog.clicked.connect(self._toggle_warnings_expand)
            self.warn_lay.addWidget(btn_tog, 0, Qt.AlignLeft)
        self.warn_container.show()
        if hasattr(self, "warn_scroll"):
            self.warn_container.adjustSize()
            want_h = self.warn_container.sizeHint().height() + 4
            cap_h = 132 if self._warnings_expanded else 92
            self.warn_scroll.setMaximumHeight(max(36, min(want_h, cap_h)))
            self.warn_scroll.show()

    def _toggle_warnings_expand(self):
        self._warnings_expanded = not self._warnings_expanded
        self._render_warnings()

    def _apply_overview_colors(self):
        if self._report is None:
            return
        dark = isDarkTheme()
        t = self.overview_table
        folder_map = {s.folder_idx: s for s in self._report.folders}
        for row in range(t.rowCount()):
            it_rank = t.item(row, 1)
            if it_rank is None:
                continue
            s = folder_map.get(it_rank.data(Qt.UserRole))
            if s is None:
                continue
            if s.rank == 1 and self._report.confidence_level != "low":
                it_rank.setForeground(GE.parse_color(CDST.c(dark, CDSTT.ok)))
            else:
                it_rank.setForeground(GE.parse_color(CDST.c(dark, CDSTT.text_2)))
            it_sc = t.item(row, 3)
            if it_sc is not None:
                sc_role = "ok" if s.total_score >= 85 else ("warn" if s.total_score >= 65 else "danger")
                it_sc.setForeground(GE.parse_color(CDST.c(dark, getattr(CDSTT, sc_role))))
            it_wr = t.item(row, 9)
            if it_wr is not None:
                wr_role = "ok" if s.win_rate >= 60 else ("gray" if s.win_rate >= 30 else "warn")
                it_wr.setForeground(GE.parse_color(CDST.c(dark, CDSTT.text_2 if wr_role == "gray" else getattr(CDSTT, wr_role))))

    def _apply_pk_colors(self):
        if self._report is None:
            return
        dark = isDarkTheme()
        t = self.pk_table
        for row, mg in enumerate(self._pk_filtered):
            if row >= t.rowCount():
                break
            it2 = t.item(row, 2)
            if it2 is None:
                continue
            has_flags = bool(any(mg.upscale_suspect.values()) or mg.color_diff or mg.aspect_diff or mg.border_diff)
            if has_flags:
                it2.setForeground(GE.parse_color(CDST.c(dark, CDSTT.warn)))
            elif mg.quality_evaluated and not mg.is_tie:
                it2.setForeground(GE.parse_color(CDST.c(dark, CDSTT.ok)))
            else:
                it2.setForeground(GE.parse_color(CDST.c(dark, CDSTT.text)))

    def _apply_unique_colors(self):
        if self._report is None:
            return
        dark = isDarkTheme()
        t = self.unique_table
        kind = self.cb_uniq_kind.currentIndex()
        for row, (_, payload) in enumerate(self._unique_rows):
            if row >= t.rowCount():
                break
            it_st = t.item(row, 4)
            if it_st is None:
                continue
            if kind == 2:
                it_st.setForeground(GE.parse_color(CDST.c(dark, CDSTT.info)))
            else:
                r = payload
                copied_slots = self._copied_unique_map.get(r.path) or []
                if r.corrupt:
                    col = CDST.c(dark, CDSTT.danger)
                elif copied_slots:
                    col = CDST.c(dark, CDSTT.ok)
                elif r.ad_flag:
                    col = CDST.c(dark, CDSTT.warn)
                else:
                    col = CDST.c(dark, CDSTT.text)
                it_st.setForeground(GE.parse_color(col))

    # ---------- 报告渲染 ----------
    def _render_report(self, report: fc.CompareReport):
        self._report = report
        self._dup_preview_pair = None
        # 重置上次残留的 PK 筛选、独有类别和搜索关键词，避免新报告被静默过滤为空
        self.cb_pk_filter.blockSignals(True)
        self.cb_pk_filter.setCurrentIndex(0)
        self.cb_pk_filter.blockSignals(False)
        self.cb_uniq_kind.blockSignals(True)
        self.cb_uniq_kind.setCurrentIndex(0)
        self.cb_uniq_kind.blockSignals(False)
        if hasattr(self, "uniq_search"):
            self._uniq_search_timer.stop()
            self.uniq_search.blockSignals(True)
            self.uniq_search.clear()
            self.uniq_search.blockSignals(False)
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
        self._render_warnings()

        # 更新标签计数
        uniq_total = sum(len(v) for v in report.unique_by_folder.values())
        corrupt_total = sum(len(v) for v in report.corrupt_by_folder.values())
        dup_total = sum(len(v) for v in report.internal_dups.values())
        self.tabs.set_label(1, f"逐图画质 PK ({len(report.matched_groups)})")
        self.tabs.set_label(2, f"独有 / 异常图 ({uniq_total + corrupt_total + dup_total})")

        # 填充汇总表格（关闭逐行重绘，统一数字居中与复选框对齐）
        ranked = sorted(report.folders, key=lambda s: s.rank)
        self._keep_checks.clear()
        t = self.overview_table
        t.setUpdatesEnabled(False)
        t.blockSignals(True)
        try:
            t.setRowCount(len(ranked))
            for row, s in enumerate(ranked):
                cb_host = QWidget(t)
                cb_host.setStyleSheet("background:transparent;")
                chl = QHBoxLayout(cb_host)
                chl.setContentsMargins(0, 0, 0, 0)
                chl.setAlignment(Qt.AlignCenter)
                cb = CheckBox(cb_host)
                cb.setFixedWidth(22)
                cb.setChecked(s.folder_idx in report.recommended_indices)
                cb.stateChanged.connect(lambda _=0: self._update_decision_bar())
                chl.addWidget(cb, 0, Qt.AlignCenter)
                t.setCellWidget(row, 0, cb_host)
                self._keep_checks[s.folder_idx] = cb

                rank_txt = f"#{s.rank} 推荐" if (s.rank == 1 and report.confidence_level != "low") else f"#{s.rank}"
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
                    if col_offset in (1, 3, 4, 5, 6, 7, 8, 9, 10):
                        it.setTextAlignment(Qt.AlignCenter)
                    t.setItem(row, col_offset, it)
            self._apply_overview_colors()
        finally:
            t.blockSignals(False)
            t.setUpdatesEnabled(True)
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
                self.pk_canvas.cb_left.addItem(label, userData=s.folder_idx)
                self.pk_canvas.cb_right.addItem(label, userData=s.folder_idx)
            left_idx = ranked[0].folder_idx if ranked else 0
            right_idx = ranked[1].folder_idx if len(ranked) >= 2 else left_idx
            self.pk_canvas.cb_left.setCurrentIndex(left_idx)
            self.pk_canvas.cb_right.setCurrentIndex(right_idx)
            self._pk_pair_indices = (left_idx, right_idx)
            self._sync_pk_combo_tooltips()
        finally:
            self._syncing_pair_combo = False
        self._populate_pk_list()

        # 更新独有图来源筛选
        self.cb_uniq_folder.blockSignals(True)
        self.cb_uniq_folder.clear()
        self.cb_uniq_folder.addItem("全部文件夹", userData=-1)
        for s in report.folders:
            self.cb_uniq_folder.addItem(f"{_folder_tag(s.folder_idx)} · {s.name}", userData=s.folder_idx)
        self.cb_uniq_folder.setCurrentIndex(0)
        self.cb_uniq_folder.blockSignals(False)
        self._populate_unique_table()

        self.btn_export_rep.setEnabled(True)
        self._update_decision_bar()

    def _switch_tab(self, index: int):
        self.stack.setCurrentIndex(index)
        if index == 1 and self._report is not None:
            if self.pk_table.rowCount() > 0 and self.pk_table.currentRow() < 0:
                self.pk_table.selectRow(0)
            self.pk_table.setFocus(Qt.OtherFocusReason)

    def _on_overview_context_menu(self, pos):
        if self._report is None:
            return
        row = self.overview_table.rowAt(pos.y())
        if row < 0:
            return
        self.overview_table.selectRow(row)
        it = self.overview_table.item(row, 1)
        if it is None:
            return
        fi = it.data(Qt.UserRole)
        s = next((x for x in self._report.folders if x.folder_idx == fi), None)
        if s is None:
            return
        menu = GE.create_glass_menu(self, isDarkTheme(), menu_cls=QMenu)
        menu.addAction("在资源管理器中打开目录", lambda: _reveal_path(s.path, toast_cb=self.show_toast))
        menu.addSeparator()
        menu.addAction(f"仅保留「{s.name}」", lambda: self._set_keep_selection({fi}))
        if self._report.recommended_indices:
            menu.addAction("恢复推荐保留方案", lambda: self._set_keep_selection(set(self._report.recommended_indices)))
        menu.addAction("全部勾选保留", lambda: self._set_keep_selection(set(self._keep_checks.keys())))
        menu.exec(self.overview_table.viewport().mapToGlobal(pos))

    def _set_keep_selection(self, keep_set: set[int]):
        for fi, cb in self._keep_checks.items():
            cb.blockSignals(True)
            cb.setChecked(fi in keep_set)
            cb.blockSignals(False)
        self._update_decision_bar()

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
        self._ov_title_full = f"[{_folder_tag(s.folder_idx)}] {s.name}  ·  总分 {s.total_score:.1f}  ·  {s.path}"
        self._elide_ov_title()
        self.lbl_ov_title.setToolTip(self._ov_title_full)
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

    def _elide_ov_title(self):
        full = getattr(self, "_ov_title_full", "")
        if not full or not hasattr(self, "lbl_ov_title"):
            return
        avail = max(120, self.lbl_ov_title.width() - 4)
        fm = QFontMetrics(self.lbl_ov_title.font())
        self.lbl_ov_title.setText(fm.elidedText(full, Qt.ElideMiddle, avail))

    def _open_overview_folder(self, row: int, _col: int):
        if self._report is None or row < 0:
            return
        it = self.overview_table.item(row, 1)
        if it is None:
            return
        fi = it.data(Qt.UserRole)
        s = next((x for x in self._report.folders if x.folder_idx == fi), None)
        if s is not None:
            _reveal_path(s.path, toast_cb=self.show_toast)

    def _sync_pk_combo_tooltips(self):
        if self._report is None or not hasattr(self, "pk_canvas"):
            return
        fmap = {s.folder_idx: s for s in self._report.folders}
        for cb in (self.pk_canvas.cb_left, self.pk_canvas.cb_right):
            fi = cb.currentData()
            s = fmap.get(fi)
            cb.setToolTip(f"[{_folder_tag(s.folder_idx)}] {s.name}\n{s.path}" if s is not None else cb.currentText())

    # ---------- PK 视图 ----------
    def _on_pk_combo_changed(self):
        if self._syncing_pair_combo or self._report is None:
            return
        self._dup_preview_pair = None
        old_l, old_r = self._pk_pair_indices
        l_idx = self.pk_canvas.cb_left.currentData()
        r_idx = self.pk_canvas.cb_right.currentData()
        if l_idx is None:
            l_idx = self.pk_canvas.cb_left.currentIndex()
        if r_idx is None:
            r_idx = self.pk_canvas.cb_right.currentIndex()
        l_idx, r_idx = int(l_idx), int(r_idx)
        # 若手动把一侧切换到与另一侧相同的文件夹，自动将另一侧智能切到原值或其他不同文件夹，避免撞车
        if l_idx == r_idx and len(self._report.folders) >= 2:
            sender = self.sender()
            all_ids = [s.folder_idx for s in self._report.folders]
            if sender is self.pk_canvas.cb_right:
                alt = old_r if (old_r in all_ids and old_r != r_idx) else next((i for i in all_ids if i != r_idx), l_idx)
                l_idx = alt
                self._syncing_pair_combo = True
                try:
                    pos = self.pk_canvas.cb_left.findData(l_idx)
                    if pos >= 0:
                        self.pk_canvas.cb_left.setCurrentIndex(pos)
                finally:
                    self._syncing_pair_combo = False
            else:
                alt = old_l if (old_l in all_ids and old_l != l_idx) else next((i for i in all_ids if i != l_idx), r_idx)
                r_idx = alt
                self._syncing_pair_combo = True
                try:
                    pos = self.pk_canvas.cb_right.findData(r_idx)
                    if pos >= 0:
                        self.pk_canvas.cb_right.setCurrentIndex(pos)
                finally:
                    self._syncing_pair_combo = False
        self._pk_pair_indices = (l_idx, r_idx)
        self._sync_pk_combo_tooltips()
        self._on_pk_selected()

    def _on_pk_context_menu(self, pos):
        if self._report is None:
            return
        row = self.pk_table.rowAt(pos.y())
        if not (0 <= row < len(self._pk_filtered)):
            return
        self.pk_table.selectRow(row)
        lp = self.pk_canvas._left_path
        rp = self.pk_canvas._right_path
        menu = GE.create_glass_menu(self, isDarkTheme(), menu_cls=QMenu)
        if lp:
            al = menu.addAction("定位左图文件", lambda: _reveal_path(lp, toast_cb=self.show_toast))
            al.setEnabled(Path(lp).exists())
        if rp:
            ar = menu.addAction("定位右图文件", lambda: _reveal_path(rp, toast_cb=self.show_toast))
            ar.setEnabled(Path(rp).exists())
        menu.addSeparator()
        menu.addAction("复位适配 (1.0x)", lambda: self.pk_canvas.set_zoom(1.0))
        menu.addAction("放大至 2x", lambda: self.pk_canvas.set_zoom(2.0))
        menu.exec(self.pk_table.viewport().mapToGlobal(pos))

    def _populate_pk_list(self):
        if self._report is None:
            return
        mode = self.cb_pk_filter.currentIndex()
        groups = list(self._report.matched_groups)
        rec_idx = self._report.recommended_indices[0] if len(self._report.recommended_indices) == 1 else -1
        if mode == 1:
            groups = sorted([g for g in groups if g.quality_evaluated], key=lambda g: g.margin, reverse=True)
        elif mode == 2:
            if rec_idx < 0:
                groups = []
                if self.tabs.current_index() == 1:
                    self.show_toast("当前为低重合度全保留模式，无单一推荐目录", "warn")
            else:
                groups = [g for g in groups if g.quality_evaluated and not g.is_tie and rec_idx not in g.winners]
        elif mode == 3:
            groups = [g for g in groups if g.color_diff or g.aspect_diff or g.border_diff or any(g.upscale_suspect.values())]
        elif mode == 4:
            groups = [g for g in groups if g.quality_evaluated and g.is_tie]
        self._pk_filtered = groups
        dark = isDarkTheme()
        t = self.pk_table
        t.setUpdatesEnabled(False)
        t.blockSignals(True)
        try:
            t.setRowCount(len(groups))
            for row, mg in enumerate(groups):
                win_str = "—" if not mg.quality_evaluated else ("平局" if mg.is_tie else "/".join(_folder_tag(fi) for fi in mg.winners))
                flags = []
                if any(mg.upscale_suspect.values()):
                    flags.append("假放大")
                if mg.color_diff:
                    flags.append("色差")
                if mg.aspect_diff or mg.border_diff:
                    flags.append("画幅")
                win_disp = f"{win_str} · {','.join(flags)}" if flags else win_str
                it0 = QTableWidgetItem(f"#{mg.group_id}")
                it1 = QTableWidgetItem(f"{mg.avg_sim * 100:.1f}%")
                it2 = QTableWidgetItem(win_disp)
                it3 = QTableWidgetItem(f"{mg.margin:.1f}" if mg.quality_evaluated else "—")
                it0.setTextAlignment(Qt.AlignCenter)
                it1.setTextAlignment(Qt.AlignCenter)
                it3.setTextAlignment(Qt.AlignCenter)
                tip_pk = f"第 #{mg.group_id} 组 · 相似度 {mg.avg_sim * 100:.1f}% · {win_disp}" + (f" · 分差 {mg.margin:.1f}" if mg.quality_evaluated else "")
                for _it in (it0, it1, it2, it3):
                    _it.setToolTip(tip_pk)
                if flags:
                    it2.setForeground(GE.parse_color(CDST.c(dark, CDSTT.warn)))
                elif mg.quality_evaluated and not mg.is_tie:
                    it2.setForeground(GE.parse_color(CDST.c(dark, CDSTT.ok)))
                t.setItem(row, 0, it0)
                t.setItem(row, 1, it1)
                t.setItem(row, 2, it2)
                t.setItem(row, 3, it3)
        finally:
            t.blockSignals(False)
            t.setUpdatesEnabled(True)
        if groups:
            t.selectRow(0)
            self._on_pk_selected()
        else:
            self._dup_preview_pair = None
            self.pk_canvas.pane_left.set_info("暂无匹配图组", "", "", False, False)
            self.pk_canvas.pane_right.set_info("暂无匹配图组", "", "", False, False)
            self.pk_canvas.load_pair("", "")

    def _resolve_pk_sides(self, mg: fc.MatchedGroup) -> tuple[int, int, bool, bool]:
        req_l, req_r = self._pk_pair_indices
        l_fi, r_fi = req_l, req_r
        auto_l = auto_r = False
        avail = sorted(mg.members.keys())
        l_ok = l_fi in mg.members
        r_ok = r_fi in mg.members
        if not l_ok and r_ok and avail:
            # 右侧已有有效图时，左侧自动补位优先避开 r_fi，防止左右撞车显示同一文件夹
            l_fi = next((k for k in avail if k != r_fi), avail[0])
            auto_l = True
        elif l_ok and not r_ok and len(avail) >= 2:
            r_fi = next((k for k in avail if k != l_fi), avail[0])
            auto_r = True
        elif not l_ok and not r_ok and avail:
            l_fi = avail[0]
            auto_l = True
            if len(avail) >= 2:
                r_fi = avail[1]
                auto_r = True
        return l_fi, r_fi, auto_l, auto_r

    def _on_pk_selected(self):
        if self._report is None:
            return
        row = self.pk_table.currentRow()
        if not (0 <= row < len(self._pk_filtered)):
            return
        self._dup_preview_pair = None
        mg = self._pk_filtered[row]
        req_l, req_r = self._pk_pair_indices
        l_fi, r_fi, auto_l, auto_r = self._resolve_pk_sides(mg)

        def _describe(pane, fi, req_fi, auto_switched=False):
            rec = mg.members.get(fi)
            if rec is None:
                pane.set_info(f"[{_folder_tag(fi)}] 缺失此画面", "缺页", "该文件夹未包含此图片", False, False)
                return ""
            is_win = mg.quality_evaluated and (fi in mg.winners) and not mg.is_tie
            is_up = bool(mg.upscale_suspect.get(fi))
            badge = "疑似假放大" if is_up else ("胜出" if is_win else ("平局" if mg.is_tie and mg.quality_evaluated else ("自动补位" if auto_switched else "")))
            sc_txt = f"{mg.total_scores.get(fi, 0):.1f} 分" if mg.quality_evaluated else "未精算"
            title_prefix = f"[原选{_folder_tag(req_fi)}缺页 → 暂显{_folder_tag(fi)}]" if auto_switched else f"[{_folder_tag(fi)}]"
            meta = (
                f"{rec.width}×{rec.height} · {_fmt_size(rec.file_size)} · {rec.fmt} · {rec.bpp:.2f} bpp\n"
                f"得分：{sc_txt}  |  块效应：{rec.blockiness:.2f}  |  原生高频：{rec.hf_residual:.2f}"
            )
            pane.set_info(f"{title_prefix} {rec.name}", badge, meta, is_win, is_up)
            return rec.path

        lp = _describe(self.pk_canvas.pane_left, l_fi, req_l, auto_switched=auto_l)
        rp = _describe(self.pk_canvas.pane_right, r_fi, req_r, auto_switched=auto_r)
        self.pk_canvas.load_pair(lp, rp)
        # 后台优先预热接下来 2 组与前 1 组（并复用自动补位逻辑），连续翻图更丝滑
        prefetch: list[str] = []
        for adj in (row + 1, row + 2, row - 1):
            if 0 <= adj < len(self._pk_filtered):
                adj_mg = self._pk_filtered[adj]
                al, ar, _, _ = self._resolve_pk_sides(adj_mg)
                for fi in (al, ar):
                    r_adj = adj_mg.members.get(fi)
                    if r_adj is not None and r_adj.path not in prefetch:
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

        def _rec_matches(rec: fc.ImageRecord) -> bool:
            if not query:
                return True
            sk = rec._search_key
            if not sk:
                sk = f"{rec.name}\n{rec.path}".casefold()
                rec._search_key = sk
            return query in sk

        if kind == 0:
            for fi, recs in self._report.unique_by_folder.items():
                if fi_filter not in (None, -1) and fi != fi_filter:
                    continue
                for r in recs:
                    if not _rec_matches(r):
                        continue
                    rows.append((name_map.get(fi, ""), r))
        elif kind == 1:
            for fi, recs in self._report.corrupt_by_folder.items():
                if fi_filter not in (None, -1) and fi != fi_filter:
                    continue
                for r in recs:
                    if not _rec_matches(r):
                        continue
                    rows.append((name_map.get(fi, ""), r))
        else:
            for fi, pairs in self._report.internal_dups.items():
                if fi_filter not in (None, -1) and fi != fi_filter:
                    continue
                for r1, r2, sim in pairs:
                    if query and not (_rec_matches(r1) or _rec_matches(r2)):
                        continue
                    rows.append((name_map.get(fi, ""), (r1, r2, sim)))

        self._unique_rows = rows
        dark = isDarkTheme()
        t = self.unique_table
        t.setUpdatesEnabled(False)
        t.blockSignals(True)
        try:
            t.setRowCount(len(rows))
            for row, (src_lbl, payload) in enumerate(rows):
                if kind == 2:
                    r1, r2, sim = payload
                    it_fmt = QTableWidgetItem(f"{r1.fmt}/{r2.fmt}" if r1.fmt != r2.fmt else (r1.fmt or "—"))
                    it_fmt.setTextAlignment(Qt.AlignCenter)
                    it_st = QTableWidgetItem(f"相似 {sim * 100:.1f}%")
                    it_st.setForeground(GE.parse_color(CDST.c(dark, CDSTT.info)))
                    it_path = QTableWidgetItem(f"{r1.name}  |  {r2.path}")
                    it_path.setToolTip(f"图 1：{r1.path}\n图 2：{r2.path}")
                    it_src = QTableWidgetItem(src_lbl)
                    it_src.setToolTip(src_lbl)
                    it_name = QTableWidgetItem(f"{r1.name} ≈ {r2.name}")
                    it_name.setToolTip(f"{r1.name}\n{r2.name}")
                    t.setItem(row, 0, it_src)
                    t.setItem(row, 1, it_name)
                    t.setItem(row, 2, QTableWidgetItem(f"{_fmt_size(r1.file_size)} / {_fmt_size(r2.file_size)}"))
                    t.setItem(row, 3, it_fmt)
                    t.setItem(row, 4, it_st)
                    t.setItem(row, 5, it_path)
                else:
                    r = payload
                    copied_slots = self._copied_unique_map.get(r.path) or []
                    if r.corrupt:
                        status, st_role = f"损坏：{r.error}", "danger"
                    elif copied_slots:
                        names_s = "、".join(nm for _, nm in copied_slots)
                        status, st_role = f"已补全至「{names_s}」", "ok"
                    elif r.ad_flag:
                        status, st_role = f"疑似广告：{r.ad_reason}", "warn"
                    else:
                        status, st_role = "独有正常图片", "gray"
                    it_fmt = QTableWidgetItem(r.fmt or "—")
                    it_fmt.setTextAlignment(Qt.AlignCenter)
                    it_st = QTableWidgetItem(status)
                    it_st.setToolTip(status)
                    if st_role != "gray":
                        it_st.setForeground(GE.parse_color(CDST.c(dark, getattr(CDSTT, st_role))))
                    it_src = QTableWidgetItem(src_lbl)
                    it_src.setToolTip(src_lbl)
                    it_name = QTableWidgetItem(r.name)
                    it_name.setToolTip(r.name)
                    it_path = QTableWidgetItem(r.path)
                    it_path.setToolTip(r.path)
                    t.setItem(row, 0, it_src)
                    t.setItem(row, 1, it_name)
                    t.setItem(row, 2, QTableWidgetItem("—" if r.corrupt else f"{r.width}×{r.height} / {_fmt_size(r.file_size)}"))
                    t.setItem(row, 3, it_fmt)
                    t.setItem(row, 4, it_st)
                    t.setItem(row, 5, it_path)
        finally:
            t.blockSignals(False)
            t.setUpdatesEnabled(True)
        if hasattr(self, "lbl_unique_empty"):
            if not rows:
                kind_name = ("独有图片", "损坏图片", "目录内重复图")[kind]
                self.lbl_unique_empty.setText(f"当前筛选条件下没有{kind_name}" if query else f"未发现{kind_name}")
                self.lbl_unique_empty.show()
            else:
                self.lbl_unique_empty.hide()
        self._sync_copy_unique_btn()

    def _sync_copy_unique_btn(self):
        can = (
            self._report is not None
            and self.cb_uniq_kind.currentIndex() == 0
            and bool(self.unique_table.selectedIndexes())
            and not self._running
            and not self._disposing
            and not self._copying
        )
        self.btn_copy_unique.setEnabled(can)

    def _preview_dup_pair_in_pk(self, r1: fc.ImageRecord, r2: fc.ImageRecord, sim: float):
        self._dup_preview_pair = (r1, r2, sim)
        self.tabs.set_index(1)
        self.pk_table.blockSignals(True)
        try:
            self.pk_table.clearSelection()
            self.pk_table.setCurrentCell(-1, -1)
        finally:
            self.pk_table.blockSignals(False)
        self.pk_canvas.pane_left.set_info(
            f"[内重复·图1] {r1.name}", f"相似 {sim * 100:.1f}%",
            f"{r1.width}×{r1.height} · {_fmt_size(r1.file_size)} · {r1.fmt}\n{r1.path}",
            False, False,
        )
        self.pk_canvas.pane_right.set_info(
            f"[内重复·图2] {r2.name}", f"相似 {sim * 100:.1f}%",
            f"{r2.width}×{r2.height} · {_fmt_size(r2.file_size)} · {r2.fmt}\n{r2.path}",
            False, False,
        )
        self.pk_canvas.load_pair(r1.path, r2.path)

    def _swap_dup_preview_if_active(self) -> bool:
        if self._dup_preview_pair is None or self._report is None:
            return False
        r1, r2, sim = self._dup_preview_pair
        self._preview_dup_pair_in_pk(r2, r1, sim)
        return True

    def _open_unique_item(self, row: int, _col: int):
        if 0 <= row < len(self._unique_rows):
            payload = self._unique_rows[row][1]
            if isinstance(payload, tuple):
                self._preview_dup_pair_in_pk(payload[0], payload[1], payload[2])
            else:
                _reveal_path(payload.path, toast_cb=self.show_toast)

    def _on_unique_context_menu(self, pos):
        row = self.unique_table.rowAt(pos.y())
        if not (0 <= row < len(self._unique_rows)):
            return
        if not any(ix.row() == row for ix in self.unique_table.selectedIndexes()):
            self.unique_table.selectRow(row)
        payload = self._unique_rows[row][1]
        menu = GE.create_glass_menu(self, isDarkTheme(), menu_cls=QMenu)
        if isinstance(payload, tuple):
            r1, r2, sim = payload
            menu.addAction("在 PK 画布中并排对比此对重复图", lambda: self._preview_dup_pair_in_pk(r1, r2, sim))
            menu.addSeparator()
            a1 = menu.addAction(f"打开图 1（{r1.name}）", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(r1.path)) if Path(r1.path).exists() else self.show_toast("文件已不存在", "warn"))
            a1.setEnabled(Path(r1.path).exists())
            menu.addAction("定位图 1", lambda: _reveal_path(r1.path, toast_cb=self.show_toast))
            a2 = menu.addAction(f"打开图 2（{r2.name}）", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(r2.path)) if Path(r2.path).exists() else self.show_toast("文件已不存在", "warn"))
            a2.setEnabled(Path(r2.path).exists())
            menu.addAction("定位图 2", lambda: _reveal_path(r2.path, toast_cb=self.show_toast))
        else:
            target = payload.path
            act_open = menu.addAction("打开原图", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(target)) if Path(target).exists() else self.show_toast("文件已不存在", "warn"))
            act_open.setEnabled(Path(target).exists())
            menu.addAction("在资源管理器中定位", lambda: _reveal_path(target, toast_cb=self.show_toast))
            if self.cb_uniq_kind.currentIndex() == 0:
                menu.addSeparator()
                gpos = self.unique_table.viewport().mapToGlobal(pos)
                act_cp = menu.addAction("补全复制到保留文件夹", lambda _=False, gp=gpos: self._copy_selected_unique(anchor_pos=gp))
                act_cp.setEnabled(not self._is_busy())
        menu.exec(self.unique_table.viewport().mapToGlobal(pos))

    def _do_copy_unique_to(self, picked: list, target_s):
        if self._is_busy():
            return
        to_copy = [
            r for r in picked
            if r.folder_idx != target_s.folder_idx
            and not any(fi_s == target_s.folder_idx for fi_s, _ in (self._copied_unique_map.get(r.path) or ()))
        ]
        if not to_copy:
            self.show_toast("所选图片已位于或已补全至目标保留文件夹", "warn")
            return
        preserve_sub = bool(getattr(self, "cb_preserve_sub", None) and self.cb_preserve_sub.isChecked())
        self._copying = True
        self._set_busy_ui(True)
        self._ensure_poll_timer()
        target_path = Path(target_s.path)
        target_fi = int(target_s.folder_idx)
        target_name = target_s.name

        def _worker():
            ok_paths: list[str] = []
            try:
                copied, errs = fc.copy_unique_images_to_folder(
                    to_copy, target_path, preserve_structure=preserve_sub,
                    ok_paths_out=ok_paths,
                )
            except Exception as exc:
                copied, errs = 0, [str(exc)]
            self._event_q.put(("copied_unique", (copied, errs, target_fi, target_name, ok_paths)))

        threading.Thread(target=_worker, daemon=True).start()

    def _copy_selected_unique(self, anchor_pos=None):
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
        menu = GE.create_glass_menu(self, isDarkTheme(), menu_cls=QMenu)
        for s in keep_summaries:
            menu.addAction(
                f"复制到 [#{s.rank}] {_folder_tag(s.folder_idx)} · {s.name}",
                lambda _=False, target=s: self._do_copy_unique_to(picked, target),
            )
        popup_pt = anchor_pos if anchor_pos is not None else self.btn_copy_unique.mapToGlobal(self.btn_copy_unique.rect().bottomLeft())
        menu.exec(popup_pt)

    # ---------- 保留决策与导出 ----------
    def _update_decision_bar(self):
        if self._report is None:
            self.btn_execute.setEnabled(False)
            self.lbl_decision.setText("尚未生成对比报告")
            return
        kept = [s for s in self._report.folders if self._keep_checks.get(s.folder_idx) and self._keep_checks[s.folder_idx].isChecked()]
        drop = [s for s in self._report.folders if s not in kept]
        reclaim = sum(s.total_bytes + int(getattr(s, "non_image_bytes", 0) or 0) for s in drop)
        mode_idx = self.cb_dispose_mode.currentIndex()
        verb = ("隔离", "移入回收站", "永久删除")[mode_idx]
        self.lbl_decision.setText(f"保留 {len(kept)} 个文件夹  ·  待{verb} {len(drop)} 个文件夹（预计释放 {_fmt_size(reclaim)}）")
        self.btn_execute.setText(f"{verb} {len(drop)} 个目录" if drop else "执行保留决策")
        can_exec = bool(kept) and bool(drop) and not self._is_busy()
        self.btn_execute.setEnabled(can_exec)
        dark = isDarkTheme()
        is_del = (mode_idx == 2)
        fg = CDST.c(dark, CDSTT.danger_solid if (is_del and hasattr(CDSTT, "danger_solid")) else (CDSTT.danger if is_del else CDSTT.clay))
        fg_hover = (
            CDST.c(dark, CDSTT.danger_solid_hover)
            if (is_del and hasattr(CDSTT, "danger_solid_hover"))
            else (GE.parse_color(fg).lighter(112).name() if is_del else CDST.c(dark, CDST.CLAY_HOVER))
        )
        on_fg = "#ffffff" if is_del else CDST.c(dark, CDSTT.text_on_clay)
        dis_bg = "rgba(255,255,255,0.05)" if dark else "rgba(28,24,20,0.05)"
        dis_fg = "rgba(255,255,255,0.32)" if dark else "rgba(28,24,20,0.34)"
        qss = (
            f"PrimaryPushButton {{ background:{fg}; color:{on_fg}; border:1px solid {fg};"
            f" border-radius:8px; padding:5px 14px; font-weight:600; outline:none; }}"
            f"PrimaryPushButton:hover {{ background:{fg_hover}; border-color:{fg_hover}; }}"
            f"PrimaryPushButton:disabled {{ background:{dis_bg}; color:{dis_fg}; border-color:{CDST.c(dark, CDSTT.border)}; }}"
        )
        if getattr(self, "_exec_btn_qss", None) != qss:
            setCustomStyleSheet(self.btn_execute, qss, qss)
            self._exec_btn_qss = qss
        GE.set_primary_button_icon_colors(self.btn_execute, on_fg, dis_fg)

    def _open_export_menu(self):
        if self._report is None:
            return
        menu = GE.create_glass_menu(self, isDarkTheme(), menu_cls=QMenu)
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
        report_ref = self._report
        target_p = Path(out_path)
        # 大数据集走后台线程流式导出，小报告直接快速落盘
        total_rows = len(report_ref.matched_groups) + sum(len(v) for v in report_ref.unique_by_folder.values())
        if total_rows > 800:
            self._exporting = True
            self._set_busy_ui(True)
            self._ensure_poll_timer()
            def _bg_export():
                try:
                    if fmt == "html":
                        fc.export_report_html(report_ref, target_p)
                    elif fmt == "md":
                        fc.export_report_markdown(report_ref, target_p)
                    else:
                        fc.export_report_csv(report_ref, target_p)
                    self._event_q.put(("exported", (True, f"已导出报告：{target_p.name}")))
                except Exception as exc:
                    self._event_q.put(("exported", (False, str(exc))))
            threading.Thread(target=_bg_export, daemon=True).start()
            self.show_toast("正在后台导出完整报告…", "ok")
            return
        try:
            if fmt == "html":
                fc.export_report_html(report_ref, target_p)
            elif fmt == "md":
                fc.export_report_markdown(report_ref, target_p)
            else:
                fc.export_report_csv(report_ref, target_p)
            self.show_toast(f"已导出报告：{target_p.name}", "ok")
        except Exception as exc:
            self.app._info("导出报告失败", str(exc))

    def _execute_decision(self):
        if self._report is None or self._is_busy():
            return
        kept = [s for s in self._report.folders if self._keep_checks.get(s.folder_idx) and self._keep_checks[s.folder_idx].isChecked()]
        drop = [s for s in self._report.folders if s not in kept]
        if not kept or not drop:
            return
        keep_paths = [s.path for s in kept]
        drop_paths = [s.path for s in drop]
        # 处置前二次防线：严禁淘汰目录与任何保留目录存在父子包含或重叠关系
        for dp in drop_paths:
            conflict = fc.find_nested_folder_conflict(keep_paths, dp)
            if conflict is not None:
                self.app._info("安全拦截", f"待处置目录「{dp}」与保留目录「{conflict[0]}」存在包含关系，已禁止执行。")
                return
        mode = ("quarantine", "recycle", "delete")[self.cb_dispose_mode.currentIndex()]
        verb = {"quarantine": "移入隔离区", "recycle": "移入系统回收站", "delete": "永久删除"}[mode]
        reclaim = _fmt_size(sum(s.total_bytes for s in drop))
        keep_lines = "\n".join(f"  ✓ {s.name}（{s.path}）" for s in kept)
        drop_lines = "\n".join(f"  ✕ {s.name} · {s.total_files} 张 / {_fmt_size(s.total_bytes)}（{s.path}）" for s in drop)
        warn_extra = ""
        if self._report.confidence_level == "low":
            warn_extra = "\n【高风险提醒】当前内容重合度过低，可能不是同一套图集！\n"
        # 仅扣除已补全复制到“当前仍保留目录”的非广告独有图，防止取消勾选目标保留目录后漏报缺页
        kept_ids = {s.folder_idx for s in kept}
        remaining_uniq = 0
        for s in drop:
            for r in self._report.unique_by_folder.get(s.folder_idx, ()):
                if r.ad_flag:
                    continue
                slots = self._copied_unique_map.get(r.path) or ()
                if not any(fi_s in kept_ids for fi_s, _ in slots):
                    remaining_uniq += 1
        if remaining_uniq > 0:
            warn_extra += f"\n提示：待处置目录中仍有 {remaining_uniq} 张未补全的非广告独有图。\n"
        # 直接复用阶段 1 单遍扫描采集到的非图片文件统计，彻底消除确认前主线程递归扫盘卡顿
        non_img_cnt = sum(int(getattr(s, "non_image_count", 0) or 0) for s in drop)
        non_img_bytes = sum(int(getattr(s, "non_image_bytes", 0) or 0) for s in drop)
        if non_img_cnt > 0:
            warn_extra += (
                f"\n【非图片文件警示】待处置目录内还包含 {non_img_cnt} 个非图片文件"
                f"（约 {_fmt_size(non_img_bytes)}），它们也会随整个目录被一并{verb}！\n"
            )
        title = "危险操作：永久删除文件夹" if mode == "delete" else f"确认{verb}"
        content = (
            f"{warn_extra}将保留：\n{keep_lines}\n\n"
            f"将{verb}（图片体积 {reclaim}）：\n{drop_lines}\n\n确认执行？"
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
                q_resolver = lambda src_dir: Path(src_dir.resolve().anchor) / af.QUARANTINE_NAME
        self._disposing = True
        self._set_busy_ui(True)
        self._ensure_poll_timer()

        def _worker():
            used_qs: list[str] = []
            try:
                done_n, errors, ok_dirs = fc.dispose_folders(
                    drop_paths, mode, q_root, af.log_jsonl,
                    quarantine_resolver=q_resolver,
                    used_quarantines_out=used_qs,
                    protected_folders=keep_paths,
                )
            except Exception as exc:
                done_n, errors, ok_dirs = 0, [str(exc)], []
            self._event_q.put(("disposed", (done_n, errors, ok_dirs, mode, used_qs)))

        threading.Thread(target=_worker, daemon=True).start()

    def _fit_overview_columns(self):
        t = getattr(self, "overview_table", None)
        if t is None:
            return
        fixed_others = (48, 82, 60, 72, 86, 92, 60, 60, 112, 52, 136)
        avail = max(0, t.viewport().width() - 2)
        extra = avail - sum(fixed_others)
        t.setColumnWidth(2, max(150, extra))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_overview_columns()
        self._elide_ov_title()

    def refresh_custom_theme(self):
        if not getattr(self, "_init_done", False):
            return
        dark = isDarkTheme()
        theme_key = (dark, CDST.get_palette())
        # 若调用方直接调用 refresh_custom_theme() 而主题已变，先同步刷新弹窗框架主题，再继续执行下方自定义刷新
        if not getattr(self, "_in_theme_refresh", False) and getattr(self, "_last_theme_key", None) != theme_key:
            self._in_theme_refresh = True
            self._last_theme_key = theme_key
            try:
                refresh_dialog_theme(self)
            finally:
                self._in_theme_refresh = False
        self._last_theme_key = theme_key
        accent = CDST.c(dark, CDSTT.clay)
        txt = CDST.c(dark, CDSTT.text)
        txt2 = CDST.c(dark, CDSTT.text_2)
        bdr = CDST.c(dark, CDSTT.border)
        track = CDST.c(dark, CDSTT.seg_track)
        bar_bg = CDST.c(dark, CDSTT.surface0 if not dark else CDSTT.glass_bar)
        if hasattr(self, "decision_bar"):
            self.decision_bar.setProperty("maximized", "true" if self.isMaximized() else "false")
            self.decision_bar.setStyleSheet(
                f"QFrame#compareDecisionBar {{ background:{bar_bg}; border-top:1px solid {bdr}; margin:0 1px; }}"
                f"QFrame#compareDecisionBar[maximized=\"true\"] {{ margin:0; }}"
            )
        if hasattr(self, "tabs"):
            self.tabs.refresh_theme()
        if hasattr(self, "lbl_opts_dirty"):
            self.lbl_opts_dirty.setStyleSheet(
                f"{CDST.glass_pill_qss(dark, 'warn', radius=8, pad='2px 8px')} font-size:11px;font-weight:600;"
            )
        self._rebuild_chips()
        self.lbl_headline.setStyleSheet(f"font-size:15px;font-weight:700;color:{txt};background:transparent;")
        self.lbl_ov_title.setStyleSheet(f"font-size:13px;font-weight:600;color:{txt};background:transparent;")
        dim_colors = {
            "res": CDST.c(dark, CDSTT.clay),
            "sharp": CDST.c(dark, CDSTT.info),
            "purity": CDST.c(dark, CDSTT.ok),
            "comp": CDST.c(dark, CDSTT.warn),
        }
        for key, (lbl, bar) in getattr(self, "_dim_bars", {}).items():
            col_c = dim_colors.get(key, accent)
            lbl.setStyleSheet(f"font-size:11px;color:{txt2};background:transparent;")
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
        if hasattr(self, "warn_scroll"):
            self.warn_scroll.setStyleSheet(
                f"QScrollArea {{ background:transparent; border:none; }}"
                f"QScrollBar:vertical {{ background:transparent; width:5px; margin:0; }}"
                f"QScrollBar::handle:vertical {{ background:{sb_c}; border-radius:2px; min-height:24px; }}"
                f"QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{ background:none; height:0; }}"
            )
            self.warn_scroll.viewport().setStyleSheet("background:transparent;")
        if self._report is not None:
            conf_role = {"high": "ok", "medium": "warn", "low": "danger"}.get(self._report.confidence_level, "gray")
            self.lbl_conf_badge.setStyleSheet(
                f"{CDST.glass_pill_qss(dark, conf_role, radius=10, pad='3px 10px')} font-size:11px;font-weight:600;"
            )
            if hasattr(self, "_summary_accent_bar"):
                self._summary_accent_bar.setStyleSheet(
                    f"background:{CDST.c(dark, getattr(CDSTT, conf_role, CDSTT.clay))};border-radius:2px;"
                )
            self._render_warnings()
            self._apply_overview_colors()
            self._apply_pk_colors()
            self._apply_unique_colors()

    def _on_escape(self):
        if (hasattr(self, "tabs") and self.tabs.current_index() == 1
                and hasattr(self, "pk_canvas") and self.pk_canvas.zoom > 1.01):
            self.pk_canvas.set_zoom(1.0)
            return
        super()._on_escape()

    def keyPressEvent(self, event):
        from PySide6.QtWidgets import QLineEdit as _QLineEdit
        if (hasattr(self, "tabs") and self.tabs.current_index() == 1
                and event.modifiers() in (Qt.NoModifier, Qt.KeypadModifier)
                and not isinstance(self.focusWidget(), (_QLineEdit, SearchLineEdit))
                and self._report is not None):
            k = event.key()
            if k == Qt.Key_Escape and self.pk_canvas.zoom > 1.01:
                self.pk_canvas.set_zoom(1.0)
                event.accept()
                return
            if k in (Qt.Key_0, Qt.Key_1):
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
            if k in (Qt.Key_BracketLeft, Qt.Key_PageUp, Qt.Key_Up) and self.pk_table.rowCount() > 0:
                cur = self.pk_table.currentRow()
                r = max(0, (cur if cur >= 0 else 0) - 1)
                self.pk_table.selectRow(r)
                event.accept()
                return
            if k in (Qt.Key_BracketRight, Qt.Key_PageDown, Qt.Key_Down) and self.pk_table.rowCount() > 0:
                cur = self.pk_table.currentRow()
                r = min(self.pk_table.rowCount() - 1, (cur if cur >= 0 else -1) + 1)
                self.pk_table.selectRow(r)
                event.accept()
                return
        super().keyPressEvent(event)

    def _cleanup_resources(self):
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._cancel.set()
        if hasattr(self, "_poll_timer"):
            self._poll_timer.stop()
        if hasattr(self, "_uniq_search_timer"):
            self._uniq_search_timer.stop()
        if hasattr(self, "pk_canvas"):
            self.pk_canvas.stop()
        self._report = None

    def done(self, result):
        if self._disposing or self._copying or self._exporting:
            self.show_toast("请等待当前文件操作或报告导出完成", "warn")
            return
        self._cleanup_resources()
        super().done(result)

    def reject(self):
        if self._disposing or self._copying or self._exporting:
            self.show_toast("请等待当前文件操作或报告导出完成", "warn")
            return
        self._cleanup_resources()
        super().reject()

    def closeEvent(self, event):
        if self._disposing or self._copying or self._exporting:
            self.show_toast("请等待当前文件操作或报告导出完成", "warn")
            event.ignore()
            return
        self._cleanup_resources()
        super().closeEvent(event)
