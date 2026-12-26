# -*- coding: utf-8 -*-
"""广告图过滤 · GUI v6「图片墙」

形态：缩略图画布（自绘卡片网格）+ 右侧详情 + 顶部极简工具栏 + 底部状态条
交互：单击选中看详情；空格/点圆圈勾选；↑↓←→ 移动；双击/Enter 大图；Ctrl+A 全选
主题：Claude 暖色（陶土橙 #d97757）
"""
import json
import copy
import html as _html
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import OrderedDict, deque
from functools import lru_cache
from pathlib import Path

import ad_filter as af
import cds_tokens as CDST
import glass_engine as GE
GE.patch_qfluent_stylesheet_manager()
from dialog_ui import AboutDialog, WorkbenchDialog, NoticeDialog
from cds_tokens import T as CDSTT       # 主题类属性（surface / text / border / 判定色 …）

from PySide6.QtCore import (QAbstractListModel, Property, QEvent, QItemSelection, QItemSelectionModel, QModelIndex,
                            QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, QUrl, Signal)
from PySide6.QtGui import (QBrush, QColor, QCursor, QDesktopServices, QFont, QFontMetrics, QIcon, QImage,
                           QLinearGradient, QPainter, QPainterPath, QKeySequence, QPalette, QShortcut,
                           QPen, QPixmap, QRadialGradient, QRegion)
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QDoubleSpinBox, QFileDialog, QFrame,
                               QHBoxLayout,
                               QLabel, QListWidgetItem, QMenu, QPushButton,
                               QGraphicsOpacityEffect, QSizePolicy, QStackedWidget, QStyle,
                               QStyledItemDelegate, QToolButton, QVBoxLayout, QWidget)

from qfluentwidgets import (CaptionLabel, CheckBox, ComboBox, FluentIcon as FIF, InfoBar,
                            InfoBarPosition, ListWidget, Pivot,
                            PrimaryPushButton, ProgressBar, PushButton,
                            SearchLineEdit, SubtitleLabel, TableWidget, TextEdit,
                            Theme, TransparentPushButton,
                            isDarkTheme, setCustomStyleSheet, setTheme, setThemeColor)
from qframelesswindow import FramelessWindow

VERDICT_TEXT = {"ad": "广告", "suspect": "疑似", "error": "异常"}
CARD_W, CARD_H = 196, 234


def _format_file_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1048576:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / 1048576:.2f} MB"


def _round_pixmap(pm: QPixmap, radius: float = 8.0) -> QPixmap:
    """为预览图裁剪平滑圆角，保持逻辑尺寸与 DPR 不变。"""
    if pm is None or pm.isNull() or pm.width() <= 4 or pm.height() <= 4:
        return pm
    dpr = max(1.0, float(pm.devicePixelRatioF()))
    out = QPixmap(pm.size())
    out.fill(Qt.transparent)
    out.setDevicePixelRatio(dpr)
    lw, lh = pm.width() / dpr, pm.height() / dpr
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    clip = QPainterPath()
    clip.addRoundedRect(QRectF(0.0, 0.0, lw, lh), radius, radius)
    p.setClipPath(clip)
    p.drawPixmap(0, 0, pm)
    p.end()
    return out


class _GenQueue:
    """扫描代次代理队列：仅投递当前活跃扫描代次的事件，并直接吸收 clean 结果统计避免主线程队列过载。"""

    def __init__(self, base_q, generation: int, get_generation,
                 roots_norm=None,
                 clean_counts=None,
                 clean_lock=None):
        self._base_q = base_q
        self._generation = generation
        self._get_generation = get_generation
        self._roots_norm = list(roots_norm or [])
        self._clean_counts = clean_counts
        self._clean_lock = clean_lock

    def put(self, item, block=True, timeout=None):
        if self._get_generation() != self._generation:
            return
        if (
            self._clean_counts is not None
            and isinstance(item, tuple)
            and len(item) == 2
            and item[0] == "item"
            and isinstance(item[1], dict)
            and item[1].get("verdict") == "clean"
        ):
            p_str = item[1].get("path", "")
            r_key = af._root_of(p_str, self._roots_norm) if (p_str and self._roots_norm) else ""
            if self._clean_lock is not None:
                with self._clean_lock:
                    self._clean_counts[r_key] = self._clean_counts.get(r_key, 0) + 1
            else:
                self._clean_counts[r_key] = self._clean_counts.get(r_key, 0) + 1
            return
        self._base_q.put(item, block=block, timeout=timeout)


# ================================================================ 缩略图缓存
class ThumbCache(QObject):
    """后台线程生成缩略图（QImage），主线程转 QPixmap 缓存；LRU 上限 400。
    工作线程严禁碰 QPixmap/QTimer——统一经 _sig_store 信号排队回主线程。"""

    ready = Signal(str)
    pendingChanged = Signal(int)
    _sig_store = Signal(object)

    def __init__(self, max_items=600, size=260):
        super().__init__()
        self._sig_store.connect(self._on_store)
        self._size = size
        self._max = max_items
        scr = QApplication.primaryScreen() if QApplication.instance() else None
        self._dpr = max(1.0, min(2.5, float(scr.devicePixelRatio()) if scr is not None else 1.0))
        self._cache: "OrderedDict[str, QPixmap]" = OrderedDict()
        self._cache_bytes: dict[str, int] = {}
        self._total_bytes = 0
        self._max_bytes = 180 * 1024 * 1024
        self._pending: dict[str, tuple[int, int]] = {}
        self._failed: set = set()
        self._path_gen: dict[str, int] = {}
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._q = deque()
        self._max_queue = 240
        self._stopped = False
        self._generation = 0
        self._threads = [threading.Thread(target=self._worker, daemon=True) for _ in range(4)]
        for t in self._threads:
            t.start()

    def set_dpr(self, dpr: float):
        """窗口跨屏移动或缩放变化时动态更新解码 DPR。"""
        val = max(1.0, min(2.5, float(dpr or 1.0)))
        if abs(val - self._dpr) > 0.05:
            self._dpr = val

    def peek(self, path: str):
        with self._lock:
            return self._cache.get(path)

    def is_failed(self, path: str) -> bool:
        with self._lock:
            return path in self._failed

    def get(self, path: str):
        with self._cond:
            if path in self._failed:
                return None
            if path in self._cache:
                self._cache.move_to_end(path)
                return self._cache[path]
            if path in self._pending:
                return None
            generation = self._generation
            pgen = self._path_gen.get(path, 0)
            self._pending[path] = (generation, pgen)
            self._q.append((generation, pgen, path))
            # 超出上限时淘汰最旧的未解码视口外任务，确保快速滚动时优先解码当前屏
            while len(self._q) > self._max_queue:
                old_gen, old_pgen, old_path = self._q.popleft()
                if self._pending.get(old_path) == (old_gen, old_pgen):
                    self._pending.pop(old_path, None)
            pending_count = len(self._pending)
            self._cond.notify()
        try:
            self.pendingChanged.emit(pending_count)
        except RuntimeError:
            pass
        return None

    def invalidate(self, paths):
        if not paths:
            return
        with self._cond:
            for p in paths:
                self._path_gen[p] = self._path_gen.get(p, 0) + 1
                self._cache.pop(p, None)
                old_b = self._cache_bytes.pop(p, 0)
                if old_b:
                    self._total_bytes = max(0, self._total_bytes - old_b)
                self._pending.pop(p, None)
                self._failed.discard(p)
            if len(self._path_gen) > 4096:
                live_keys = set(self._cache) | set(self._pending)
                self._path_gen = {k: v for k, v in self._path_gen.items() if k in live_keys}
            pending_count = len(self._pending)
        try:
            self.pendingChanged.emit(pending_count)
        except RuntimeError:
            pass

    def clear(self):
        with self._cond:
            self._generation += 1
            self._cache.clear()
            self._cache_bytes.clear()
            self._total_bytes = 0
            self._pending.clear()
            self._failed.clear()
            self._path_gen.clear()
            self._q.clear()
            self._cond.notify_all()
        try:
            self.pendingChanged.emit(0)
        except RuntimeError:
            pass

    def _worker(self):
        while True:
            with self._cond:
                while not self._q and not self._stopped:
                    self._cond.wait(timeout=0.5)
                if self._stopped:
                    return
                if not self._q:
                    continue
                # LIFO 出队：优先解码最新滚入视口的图片
                job = self._q.pop()
                if job is None:
                    return
                generation, pgen, path = job
                if generation != self._generation or pgen != self._path_gen.get(path, 0):
                    continue
            try:
                from PIL import ImageOps
                dpr = self._dpr
                tw = max(1, int(round(252 * dpr)))
                th = max(1, int(round(220 * dpr)))
                decode_dim = max(self._size, tw, th)
                img, _ = af.load_display_image(Path(path), decode_dim)
                if img.width > tw or img.height > th:
                    scale = min(tw / max(1, img.width), th / max(1, img.height))
                    nw = max(1, int(round(img.width * scale)))
                    nh = max(1, int(round(img.height * scale)))
                    try:
                        import cv2
                        import numpy as np
                        from PIL import Image as _PILImage
                        img = _PILImage.fromarray(
                            cv2.resize(np.asarray(img), (nw, nh), interpolation=cv2.INTER_AREA)
                        )
                    except Exception:
                        img = ImageOps.contain(img, (tw, th))
                try:
                    raw = img._rgb_arr if hasattr(img, "_rgb_arr") else img.tobytes()
                    qimg = QImage(raw, img.width, img.height, img.width * 3, QImage.Format_RGB888).convertToFormat(QImage.Format_RGB32)
                    self._sig_store.emit((generation, pgen, path, qimg, img.width, img.height, False, dpr))
                except RuntimeError:
                    return  # 对象已销毁（关窗瞬间）
            except Exception:
                try:
                    self._sig_store.emit((generation, pgen, path, None, 0, 0, True, 1.0))
                except RuntimeError:
                    return

    def _on_store(self, data):
        if len(data) == 6:
            # 兼容既有单元测试直接传 6 元组调用 _on_store((gen, path, buf, w, h, failed))
            generation, path, buf, w, h, failed = data
            pgen = self._path_gen.get(path, 0)
            dpr = 1.0
        else:
            generation, pgen, path, buf, w, h, failed = data[:7]
            dpr = data[7] if len(data) > 7 else 1.0
        with self._lock:
            stale = generation != self._generation or pgen != self._path_gen.get(path, 0)
            if stale:
                # 仅在 _pending 仍属于同一旧代次时才移除，绝不误删 invalidate 后新发起的任务占位
                if self._pending.get(path) == (generation, pgen):
                    self._pending.pop(path, None)
                pending_count = len(self._pending)
        if stale:
            try:
                self.pendingChanged.emit(pending_count)
            except RuntimeError:
                pass
            return
        if failed:
            self._mark_failed(path)
        else:
            self._store(path, buf, w, h, dpr)

    def _store(self, path, buf, w, h, dpr=1.0):
        if w <= 0 or h <= 0 or buf is None:
            self._mark_failed(path)
            return
        if isinstance(buf, QImage):
            qimg = buf
        else:
            if not buf:
                self._mark_failed(path)
                return
            qimg = QImage(buf, w, h, w * 3, QImage.Format_RGB888).copy()
        pm = QPixmap.fromImage(qimg)
        if pm.isNull():
            self._mark_failed(path)
            return
        if dpr > 1.0:
            pm.setDevicePixelRatio(dpr)
        nbytes = max(1, pm.width() * pm.height() * 4)
        with self._lock:
            old_b = self._cache_bytes.pop(path, 0)
            if old_b:
                self._total_bytes = max(0, self._total_bytes - old_b)
            self._cache[path] = pm
            self._cache.move_to_end(path)
            self._cache_bytes[path] = nbytes
            self._total_bytes += nbytes
            while len(self._cache) > self._max or (len(self._cache) > 16 and self._total_bytes > self._max_bytes):
                ev_k, _ = self._cache.popitem(last=False)
                ev_b = self._cache_bytes.pop(ev_k, 0)
                self._total_bytes = max(0, self._total_bytes - ev_b)
            self._pending.pop(path, None)
            pending_count = len(self._pending)
        self.pendingChanged.emit(pending_count)
        self.ready.emit(path)

    def _mark_failed(self, path):
        with self._lock:
            self._pending.pop(path, None)
            self._failed.add(path)
            if len(self._failed) > 4096:
                self._failed.clear()
            pending_count = len(self._pending)
        self.pendingChanged.emit(pending_count)
        self.ready.emit(path)

    def stop(self):
        """停止工作线程（App 关闭时调用，避免销毁后 emit）。"""
        with self._cond:
            self._stopped = True
            self._q.clear()
            self._pending.clear()
            self._cond.notify_all()
        for t in getattr(self, "_threads", ()):
            if t.is_alive():
                t.join(timeout=0.2)


# ================================================================ 数据模型
class ResultModel(QAbstractListModel):
    def __init__(self):
        super().__init__()
        self.items: list = []
        self._item_by_path: dict = {}
        self.checked: set = set()
        self.sim_map: dict = {}
        self.sim_groups: list = []

    def rowCount(self, parent=QModelIndex()):
        return len(self.items)

    def data(self, idx, role=Qt.DisplayRole):
        if not idx.isValid() or idx.row() >= len(self.items):
            return None
        it = self.items[idx.row()]
        if role == Qt.DisplayRole:
            return Path(it["path"]).name
        if role == Qt.UserRole:
            return it["path"]
        if role == Qt.ToolTipRole:
            reasons = "; ".join(h.get("label", "") for h in it.get("reasons", []))
            return (f"{it['path']}\n判定：{VERDICT_TEXT.get(it['verdict'], it['verdict'])}"
                    f"  分数 {it.get('score', 0):.0f}\n原因：{reasons}")
        return None

    def reset_items(self, items):
        self.beginResetModel()
        self.items = list(items)
        self.endResetModel()


# ================================================================ 卡片绘制
class CardDelegate(QStyledItemDelegate):
    def __init__(self, thumbs, model, parent=None):
        super().__init__(parent)
        self.thumbs = thumbs
        self.model = model
        self._f_name = QFont("Microsoft YaHei UI")
        self._f_name.setPixelSize(12)
        self._f_name.setWeight(QFont.DemiBold)
        self._f_reason = QFont("Microsoft YaHei UI")
        self._f_reason.setPixelSize(11)
        self._f_badge = QFont("Microsoft YaHei UI")
        self._f_badge.setPixelSize(10)
        self._f_badge.setBold(True)
        self._fm_name = QFontMetrics(self._f_name)
        self._fm_reason = QFontMetrics(self._f_reason)
        self._fm_badge = QFontMetrics(self._f_badge)
        self._birth: dict = {}   # path -> 出生时刻（入场动画用）
        self._birth_timer = QTimer(parent or self)
        self._birth_timer.setInterval(30)
        self._birth_timer.timeout.connect(self._tick_birth)
        self._hover_prog: dict[str, float] = {}
        self._hovered_path: str | None = None
        self._cursor_pos: QPointF | None = None
        self._check_pop: dict[str, float] = {}
        self._fx_timer = QTimer(parent or self)
        self._fx_timer.setInterval(24)
        self._fx_timer.timeout.connect(self._tick_fx)
        self.dark = True
        self.density = CDST.DEFAULT_DENSITY
        self._dspec = CDST.density_spec(self.density)
        self._elide_cache: "OrderedDict[tuple[str, int, str], str]" = OrderedDict()
        self._name_ext_cache: "OrderedDict[str, tuple[str, str]]" = OrderedDict()

    def _update_paths(self, paths=None, extra_rects=None):
        """仅重绘受影响卡片所在的局部脏区，消除鼠标移动时的全视口重绘风暴。"""
        view = self.parent()
        if view is None or not hasattr(view, "viewport"):
            return
        try:
            vp = view.viewport()
            if not paths and not extra_rects:
                return
            vp_rect = vp.rect()
            reg = QRegion()
            want = set(paths or ())
            if want:
                items = self.model.items
                n = len(items)
                if n > 0:
                    gs = view.gridSize()
                    step_w = max(1, gs.width())
                    step_h = max(1, gs.height())
                    # 直接用真实几何探测可见起止索引，彻底避免临界窗口宽度下整除估算列数偏移导致悬停残影
                    top_idx = view.indexAt(QPoint(min(vp_rect.width() - 1, step_w // 2), min(vp_rect.height() - 1, step_h // 2)))
                    bot_idx = view.indexAt(QPoint(max(0, vp_rect.width() - 8), max(0, vp_rect.height() - 8)))
                    cols = max(1, vp_rect.width() // step_w)
                    if top_idx.isValid():
                        first_row = max(0, top_idx.row() - cols)
                    else:
                        sb_val = view.verticalScrollBar().value()
                        first_row = max(0, (sb_val // step_h - 1) * cols)
                    if bot_idx.isValid():
                        end_row = min(n, bot_idx.row() + cols * 2 + 1)
                    else:
                        vis_rows = ((vp_rect.height() // step_h) + 3) * cols
                        end_row = min(n, first_row + vis_rows)
                    for r in range(first_row, end_row):
                        if items[r]["path"] in want:
                            vr = view.visualRect(self.model.index(r, 0)).adjusted(-8, -8, 8, 8)
                            inter = vr.intersected(vp_rect)
                            if not inter.isEmpty():
                                reg = reg.united(inter)
            for er in (extra_rects or ()):
                inter = er.intersected(vp_rect)
                if not inter.isEmpty():
                    reg = reg.united(inter)
            if not reg.isEmpty():
                vp.update(reg)
        except RuntimeError:
            pass

    def set_cursor_pos(self, pos, hovered_path: str | None):
        pt = QPointF(pos) if pos is not None else None
        hover_changed = hovered_path != self._hovered_path
        old_pos = self._cursor_pos
        if pt is None or old_pos is None:
            pos_changed = pt != old_pos
        else:
            pos_changed = abs(pt.x() - old_pos.x()) >= 2.0 or abs(pt.y() - old_pos.y()) >= 2.0
        if not hover_changed and not pos_changed:
            return
        dirty_paths = set()
        if self._hovered_path:
            dirty_paths.add(self._hovered_path)
        if hovered_path:
            dirty_paths.add(hovered_path)
        dirty_rects = []
        # 仅重绘新旧光标动态高光半径覆盖的卡片局部区域（±180px）
        for p_ref in (old_pos, pt):
            if p_ref is not None:
                dirty_rects.append(QRect(int(p_ref.x()) - 180, int(p_ref.y()) - 180, 360, 360))
        self._cursor_pos = pt
        if hover_changed:
            if self._hovered_path and self._hovered_path not in self._hover_prog:
                self._hover_prog[self._hovered_path] = 1.0
            self._hovered_path = hovered_path
            if hovered_path and hovered_path not in self._hover_prog:
                self._hover_prog[hovered_path] = 0.0
        if (self._hovered_path or self._hover_prog or self._check_pop) and not self._fx_timer.isActive():
            self._fx_timer.start()
        self._update_paths(dirty_paths, dirty_rects)

    def note_check(self, path: str):
        if path:
            self._check_pop[path] = time.monotonic()
            if not self._fx_timer.isActive():
                self._fx_timer.start()
            self._update_paths({path})

    def _tick_fx(self):
        alive = False
        now = time.monotonic()
        dirty = set(self._hover_prog.keys()) | set(self._check_pop.keys())
        # 平滑悬停插值
        next_hover = {}
        for k, v in self._hover_prog.items():
            target = 1.0 if k == self._hovered_path else 0.0
            nv = v + (target - v) * 0.28
            if abs(nv - target) < 0.02:
                nv = target
            if nv > 0.005 or target > 0.0:
                next_hover[k] = nv
                if nv != target:
                    alive = True
        self._hover_prog = next_hover
        # 勾选弹跳寿命 240ms
        self._check_pop = {k: t0 for k, t0 in self._check_pop.items() if now - t0 < 0.24}
        if self._check_pop:
            alive = True
        if not alive:
            self._fx_timer.stop()
        if dirty:
            self._update_paths(dirty)

    def set_density(self, density: str):
        new_density = density if density in CDST.DENSITIES else CDST.DEFAULT_DENSITY
        if new_density != self.density:
            self._elide_cache.clear()
        self.density = new_density
        self._dspec = CDST.density_spec(self.density)

    def _elide_cached(self, text: str, width: int, kind: str) -> str:
        key = (text, int(width), kind)
        cached = self._elide_cache.get(key)
        if cached is not None:
            self._elide_cache.move_to_end(key)
            return cached
        if kind == "bidir":
            res = self._elide_bidir(text, self._fm_name, width)
        elif kind == "ext":
            res = self._fm_badge.elidedText(text, Qt.ElideRight, width)
        elif kind == "reason":
            res = self._fm_reason.elidedText(text, Qt.ElideRight, width)
        else:
            res = self._fm_reason.elidedText(text, Qt.ElideMiddle, width)
        self._elide_cache[key] = res
        while len(self._elide_cache) > 1024:
            self._elide_cache.popitem(last=False)
        return res

    def note_birth(self, paths):
        now = time.monotonic()
        for x in paths:
            self._birth[x] = now
        self._prune_birth()
        if self._birth and not self._birth_timer.isActive():
            self._birth_timer.start()

    def _tick_birth(self):
        now = time.monotonic()
        dirty = set(self._birth.keys())
        self._birth = {k: v for k, v in self._birth.items() if now - v < 0.28}
        if not self._birth:
            self._birth_timer.stop()
        if dirty:
            self._update_paths(dirty)

    def _prune_birth(self):
        now = time.monotonic()
        if len(self._birth) > 512:
            self._birth = {k: v for k, v in self._birth.items() if now - v < 0.3}

    @staticmethod
    def _elide_bidir(name, fm, width):
        """双向智能截断：保留扩展名，中间用 … 连接。"""
        if fm.horizontalAdvance(name) <= width:
            return name
        stem, dot, ext = name.rpartition(".")
        tail = (stem[-6:] + dot + ext) if dot else name[-8:]
        tail_w = fm.horizontalAdvance("…" + tail)
        head_budget = width - tail_w
        if head_budget <= 12:
            return fm.elidedText(name, Qt.ElideMiddle, width)
        raw_src = stem if dot else name
        head = fm.elidedText(raw_src, Qt.ElideRight, head_budget)
        if head.endswith("…"):
            head = head[:-1]
        if not head:
            return fm.elidedText(name, Qt.ElideMiddle, width)
        res = head + "…" + tail
        if fm.horizontalAdvance(res) > width:
            return fm.elidedText(name, Qt.ElideMiddle, width)
        return res

    def paint(self, p, opt, idx):
        if idx.row() >= len(self.model.items):
            return
        it = self.model.items[idx.row()]
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        # —— 入场动画：250ms scale 0.88→1 + 渐显（首帧保留可辨识底透明度）——
        born = self._birth.get(it["path"])
        if born is not None:
            age = time.monotonic() - born
            if age < 0:
                p.restore()
                return
            if age < 0.25:
                k = age / 0.25
                p.setOpacity(0.35 + 0.65 * k)
                s = 0.88 + 0.12 * k
                c = opt.rect.center()
                p.translate(c.x(), c.y())
                p.scale(s, s)
                p.translate(-c.x(), -c.y())
        try:
            _win = self.parent().window() if self.parent() else None
            _t = getattr(_win, "theme", None)
            dark = (_t == "dark") if _t in ("dark", "light") else self.dark
        except Exception:
            dark = self.dark
        r = QRect(opt.rect).adjusted(5, 5, -5, -5)
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        hovered = bool(opt.state & QStyle.StateFlag.State_MouseOver)
        focused = bool(opt.state & QStyle.StateFlag.State_HasFocus)
        checked = it["path"] in self.model.checked
        accent_hex = CDST.c(dark, CDSTT.clay)
        accent_rgb = CDST.accent_rgb(dark)

        # —— 单层极淡投影 + 平滑悬停起浮（移除阈值硬跳，全程 60fps 线性插值）——
        h_prog = self._hover_prog.get(it["path"], 1.0 if hovered else 0.0)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 14 if dark else 8))
        p.drawRoundedRect(QRectF(r.left() + 1.5, r.top() + 2.0, r.width() - 3, r.height() - 1.5),
                          CDST.R_CARD, CDST.R_CARD)
        if h_prog > 0.01:
            p.setBrush(QColor(0, 0, 0, int((18 if dark else 10) * h_prog)))
            p.drawRoundedRect(QRectF(r.left() + 2, r.top() + 3.5 + 2.0 * h_prog,
                                     r.width() - 4, r.height() - 2),
                              CDST.R_CARD, CDST.R_CARD)
            p.translate(0, CDST.CARD_HOVER_LIFT * h_prog)

        # —— 单层简洁圆角底板 + 清晰区分勾选/选中/键盘焦点边框 ——
        rf = QRectF(r)
        local_cursor = None
        if self._cursor_pos is not None and rf.adjusted(-36, -36, 36, 36).contains(self._cursor_pos):
            local_cursor = QPointF(self._cursor_pos.x(), self._cursor_pos.y() - CDST.CARD_HOVER_LIFT * h_prog)
        card_fill = _qc(CDST.c(dark, CDSTT.glass_card))
        GE.paint_glass_surface(
            p, rf, dark,
            radius=float(CDST.R_CARD),
            fill_color=card_fill,
            top_specular=True,
            rim_width=0.0,
            draw_border=False,
            cursor_pos=local_cursor,
            accent_rgb=accent_rgb if (checked or selected or hovered) else None,
        )
        if checked or selected:
            p.setPen(Qt.NoPen)
            tint = _qc(CDST.c(dark, CDSTT.clay_fill))
            tint.setAlpha(int(tint.alpha() * (0.90 if checked else 0.45)))
            p.setBrush(tint)
            p.drawRoundedRect(rf, CDST.R_CARD, CDST.R_CARD)

        p.setBrush(Qt.NoBrush)
        if checked:
            p.setPen(QPen(_qc(accent_hex), 2.0))
            p.drawRoundedRect(rf.adjusted(1.0, 1.0, -1.0, -1.0), CDST.R_CARD - 1.0, CDST.R_CARD - 1.0)
        elif selected:
            sel_edge = QColor(*accent_rgb, 185 if dark else 165)
            p.setPen(QPen(sel_edge, 1.5))
            p.drawRoundedRect(rf.adjusted(0.75, 0.75, -0.75, -0.75), CDST.R_CARD - 0.75, CDST.R_CARD - 0.75)
        elif hovered or h_prog > 0.25:
            p.setPen(QPen(_qc(CDST.c(dark, CDSTT.glass_rim_hover)), 1.2))
            p.drawRoundedRect(rf.adjusted(0.6, 0.6, -0.6, -0.6), CDST.R_CARD - 0.6, CDST.R_CARD - 0.6)
        else:
            p.setPen(QPen(_qc(CDST.c(dark, CDSTT.glass_rim)), 1.0))
            p.drawRoundedRect(rf.adjusted(0.5, 0.5, -0.5, -0.5), CDST.R_CARD - 0.5, CDST.R_CARD - 0.5)
        if focused:
            inset = 4.0 if checked else 2.5
            focus_pen = QPen(QColor(*accent_rgb, 210 if dark else 190), 1.2, Qt.DotLine)
            p.setPen(focus_pen)
            p.drawRoundedRect(rf.adjusted(inset, inset, -inset, -inset), max(2.0, CDST.R_CARD - inset), max(2.0, CDST.R_CARD - inset))

        # —— 满幅圆角预览区 ——
        footer_h = self._dspec["footer_h"]
        img_r = QRect(r.left() + 6, r.top() + 6, r.width() - 12, max(40, r.height() - footer_h - 6))
        img_clip = QPainterPath()
        img_clip.addRoundedRect(img_r, CDST.R_LG, CDST.R_LG)
        p.save()
        p.setClipPath(img_clip)
        p.fillRect(img_r, _qc(CDST.c(dark, CDSTT.surface3)))
        pix = self.thumbs.get(it["path"])
        if pix is not None and not pix.isNull():
            dpr_p = max(1.0, float(pix.devicePixelRatioF()))
            pw, ph = pix.width() / dpr_p, pix.height() / dpr_p
            if pw > 0 and ph > 0:
                scale = min(img_r.width() / pw, img_r.height() / ph)
                dw, dh = max(1, int(round(pw * scale))), max(1, int(round(ph * scale)))
                target = QRect(img_r.left() + (img_r.width() - dw) // 2,
                               img_r.top() + (img_r.height() - dh) // 2, dw, dh)
                if dw < img_r.width() - 2 or dh < img_r.height() - 2:
                    t_clip = QPainterPath()
                    t_clip.addRoundedRect(QRectF(target), 4.0, 4.0)
                    p.setClipPath(t_clip, Qt.IntersectClip)
                p.drawPixmap(target, pix)
        elif self.thumbs.is_failed(it["path"]):
            p.setPen(_qc(CDST.c(dark, CDSTT.text_3)))
            p.setFont(self._f_reason)
            p.drawText(img_r, Qt.AlignCenter, "无法预览")
        else:
            # 骨架屏 + 主题色微光扫过
            t = (time.monotonic() % 2.0) / 2.0
            w = img_r.width()
            gx = img_r.left() - w + t * 2.0 * w
            g = QLinearGradient(gx, img_r.top(), gx + w * 0.35, img_r.bottom())
            sheen = QColor(*accent_rgb, 24 if dark else 16)
            g.setColorAt(0.0, QColor(0, 0, 0, 0))
            g.setColorAt(0.35, QColor(0, 0, 0, 0))
            g.setColorAt(0.50, sheen)
            g.setColorAt(0.65, QColor(0, 0, 0, 0))
            g.setColorAt(1.0, QColor(0, 0, 0, 0))
            p.fillRect(img_r, QBrush(g))
        p.restore()
        # 缩略图单层极淡 1px 内切边
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 24) if dark else QColor(0, 0, 0, 14), 1.0))
        p.drawRoundedRect(QRectF(img_r).adjusted(0.5, 0.5, -0.5, -0.5), CDST.R_LG - 0.5, CDST.R_LG - 0.5)

        # —— 左上角液态玻璃勾选圆圈（与右上角判定胶囊顶边严格对齐，保持 +24,+24 点击命中）——
        cr = QRect(img_r.left() + 6, img_r.top() + 5, 22, 22)
        pop_t0 = self._check_pop.get(it["path"])
        pop_scale = 1.0
        if pop_t0 is not None:
            age = time.monotonic() - pop_t0
            if 0.0 <= age < 0.24:
                pop_scale = 1.0 + 0.18 * math.sin((age / 0.24) * math.pi)
        p.save()
        if pop_scale != 1.0:
            cc = QPointF(cr.center())
            p.translate(cc.x(), cc.y())
            p.scale(pop_scale, pop_scale)
            p.translate(-cc.x(), -cc.y())
        if checked:
            cg = QLinearGradient(cr.left(), cr.top(), cr.left(), cr.bottom())
            ac = _qc(accent_hex)
            cg.setColorAt(0.0, ac.lighter(118))
            cg.setColorAt(1.0, ac)
            p.setBrush(QBrush(cg))
            p.setPen(QPen(QColor(255, 255, 255, 175), 1.0))
            p.drawEllipse(cr)
            p.setPen(QPen(_qc(CDST.c(dark, CDSTT.text_on_clay)), 2.0))
            p.drawLine(cr.left() + 6, cr.center().y(), cr.center().x() - 1, cr.bottom() - 7)
            p.drawLine(cr.center().x() - 1, cr.bottom() - 7, cr.right() - 5, cr.top() + 7)
        else:
            # 高对比双圈勾选圆环（深外描边 + 纯白内环 + 暗磨砂芯），纯白底与深黑底图片上均清晰可辨
            p.setBrush(QColor(18, 20, 26, 128 if hovered else 86))
            p.setPen(QPen(QColor(255, 255, 255, 245 if hovered else 218), 1.5))
            p.drawEllipse(cr)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(0, 0, 0, 118), 1.0))
            p.drawEllipse(QRectF(cr).adjusted(-0.8, -0.8, 0.8, 0.8))
            if hovered or h_prog > 0.35:
                p.setPen(QPen(QColor(255, 255, 255, int(round(165 * max(h_prog, 0.45 if hovered else 0.0)))), 1.6))
                p.drawLine(cr.left() + 6, cr.center().y(), cr.center().x() - 1, cr.bottom() - 7)
                p.drawLine(cr.center().x() - 1, cr.bottom() - 7, cr.right() - 5, cr.top() + 7)
        p.restore()

        # —— 右上角语义判定清晰胶囊（广告/疑似/异常）——
        vrole = CDST.ROLE_BY_VERDICT.get(it["verdict"], "info")
        vc, _, vedge = CDST.sem(dark, vrole)
        vtext = VERDICT_TEXT.get(it["verdict"], it["verdict"])
        vtw = self._fm_badge.horizontalAdvance(vtext)
        vbw = vtw + 20
        vbr = QRectF(img_r.right() - vbw - 5, img_r.top() + 5, vbw, 19)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 32 if dark else 16))
        p.drawRoundedRect(vbr.adjusted(0.0, 1.0, 0.0, 1.0), 9.5, 9.5)
        p.setBrush(QColor(20, 22, 27, 224) if dark else QColor(255, 255, 255, 240))
        p.setPen(QPen(_qc(vedge), 1.0))
        p.drawRoundedRect(vbr, 9.5, 9.5)
        dot_col = _qc(vc)
        glow_col = QColor(dot_col)
        glow_col.setAlpha(72)
        p.setPen(Qt.NoPen)
        p.setBrush(glow_col)
        p.drawEllipse(QRectF(vbr.left() + 4.5, vbr.top() + 5, 9, 9))
        p.setBrush(dot_col)
        p.drawEllipse(QRectF(vbr.left() + 6, vbr.top() + 6.5, 6, 6))
        p.setPen(dot_col)
        p.setFont(self._f_badge)
        p.drawText(QRectF(vbr.left() + 14, vbr.top(), vtw + 4, vbr.height()),
                   Qt.AlignLeft | Qt.AlignVCenter, vtext)

        # —— 右下角相似组磨砂玻璃徽标（图片区内）——
        gi = self.model.sim_map.get(it["path"])
        if gi is not None and 0 <= gi < len(self.model.sim_groups):
            stxt = f"⟲{len(self.model.sim_groups[gi])}"
            sw = self._fm_badge.horizontalAdvance(stxt) + 12
            sr = QRectF(img_r.right() - sw - 5, img_r.bottom() - 22, sw, 18)
            p.setPen(QPen(QColor(255, 255, 255, 90), 0.9))
            p.setBrush(QColor(16, 18, 22, 196))
            p.drawRoundedRect(sr, 6.0, 6.0)
            # 深色徽标底上固定配高亮度深色模式琥珀字，浅色/深色主题下对比度均超 10:1
            p.setPen(_qc(CDST.c(True, CDSTT.warn)))
            p.setFont(self._f_badge)
            p.drawText(sr, Qt.AlignCenter, stxt)

        # —— 底部文字信息区（按密度自适应）——
        y0 = img_r.bottom() + 6
        p_key = it["path"]
        cached_ne = self._name_ext_cache.get(p_key)
        if cached_ne is not None:
            base_name, ext = cached_ne
            self._name_ext_cache.move_to_end(p_key)
        else:
            base_name = os.path.basename(p_key)
            _, raw_ext = os.path.splitext(base_name)
            ext = raw_ext.lstrip(".").upper()
            self._name_ext_cache[p_key] = (base_name, ext)
            while len(self._name_ext_cache) > 1024:
                self._name_ext_cache.popitem(last=False)
        ext_w = 0
        if ext:
            btxt = self._elide_cached(ext, 34, "ext")
            bw = self._fm_badge.horizontalAdvance(btxt) + 10
            ext_w = bw + 6
            br = QRect(r.right() - bw - 8, y0 + 1, bw, 15)
            p.setPen(Qt.NoPen)
            p.setBrush(_qc(CDST.c(dark, CDSTT.muted)))
            p.drawRoundedRect(br, CDST.R_SM, CDST.R_SM)
            p.setPen(_qc(CDST.c(dark, CDSTT.text_3)))
            p.setFont(self._f_badge)
            p.drawText(br, Qt.AlignCenter, btxt)

        name_w = max(40, r.width() - 18 - ext_w)
        name = self._elide_cached(base_name, name_w, "bidir")
        p.setPen(_qc(accent_hex) if (checked or selected) else _qc(CDST.c(dark, CDSTT.text)))
        p.setFont(self._f_name)
        p.drawText(QRect(r.left() + 9, y0, name_w, 17), Qt.AlignLeft | Qt.AlignVCenter, name)

        if self._dspec["show_reason"]:
            reason = self._elide_cached(
                "; ".join(h.get("label", "") for h in it["reasons"]),
                r.width() - 18, "reason")
            p.setPen(_qc(CDST.c(dark, CDSTT.text_2)))
            p.setFont(self._f_reason)
            p.drawText(QRect(r.left() + 9, y0 + 21, r.width() - 18, 15),
                       Qt.AlignLeft | Qt.AlignVCenter, reason)
            folder_y = y0 + 40
        else:
            folder_y = y0 + 20

        folder = it.get("_folder") or ""
        if folder:
            ftext = self._elide_cached(folder, r.width() - 32, "folder")
            p.setPen(Qt.NoPen)
            p.setBrush(_qc(CDST.c(dark, CDSTT.text_3)))
            p.drawRoundedRect(QRect(r.left() + 9, folder_y + 4, 10, 7), 2, 2)
            p.drawRoundedRect(QRect(r.left() + 9, folder_y + 2, 5, 2), 1, 1)
            p.setPen(_qc(CDST.c(dark, CDSTT.text_3)))
            p.setFont(self._f_reason)
            p.drawText(QRect(r.left() + 23, folder_y, r.width() - 32, 15),
                       Qt.AlignLeft | Qt.AlignVCenter, ftext)
        p.restore()

    def sizeHint(self, opt, idx):
        return QSize(self._dspec["card_w"], self._dspec["card_h"])


# ================================================================ 文件夹条
class FolderChip(QWidget):
    """文件夹 chip：名称 + 扫描进度 + ✕ 一键移除。"""

    def __init__(self, path, name, app, parent=None):
        super().__init__(parent)
        self.app = app
        self.path = path
        self.setObjectName("folderChip")
        self.setAttribute(Qt.WA_StyledBackground, True)  # QWidget 走 QSS 背景必须开
        self.setToolTip(str(path))
        lay = QHBoxLayout(self)
        lay.setContentsMargins(9, 2, 4, 2)
        lay.setSpacing(2)
        self.lbl = QLabel(name, self)
        self.lbl.setMaximumWidth(160)
        lay.addWidget(self.lbl)
        self.btn_x = QToolButton(self)
        self.btn_x.setText("✕")
        self.btn_x.setToolTip("移除该文件夹")
        self.btn_x.setCursor(Qt.PointingHandCursor)
        self.btn_x.setFixedSize(16, 16)
        self.btn_x.clicked.connect(lambda: app.remove_folder(path))
        lay.addWidget(self.btn_x)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._menu)
        self.setProperty("done", False)
        self.setProperty("active", False)

    def text(self):
        return self.lbl.text()

    def set_state(self, text, done, active):
        text = QFontMetrics(self.lbl.font()).elidedText(text, Qt.ElideMiddle, 160)
        if self.lbl.text() != text:
            self.lbl.setText(text)
        if self.property("done") != done or self.property("active") != active:
            self.setProperty("done", done)
            self.setProperty("active", active)
            self.style().unpolish(self)
            self.style().polish(self)

    def _menu(self, pos):
        menu = GE.create_glass_menu(self, isDarkTheme(), menu_cls=QMenu)
        def _open():
            if Path(self.path).exists():
                QDesktopServices.openUrl(QUrl.fromLocalFile(self.path))
            else:
                self.app._toast('源文件夹已不存在', ok=False)
        menu.addAction("在资源管理器中打开", _open)
        menu.addSeparator()
        act_rm = menu.addAction("移除该文件夹", lambda: self.app.remove_folder(self.path))
        if self.app._scan_running() or self.app._disposing or self.app._file_busy:
            act_rm.setEnabled(False)
        menu.exec(self.mapToGlobal(pos))


class FolderBar(GE.GlassPanel):
    """已导入文件夹的液态玻璃 chip 条：显示每个文件夹 已完成/总数，扫完打 ✓。
    引擎的 folders / folder_progress 消息驱动，扫描时实时更新。"""

    def __init__(self, app, parent=None):
        super().__init__(parent, role='bar', borders=('bottom',), top_specular=False, pointer_glow=True)
        self.app = app
        self.setObjectName("folderBar")
        self.setFixedHeight(38)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 4, 16, 4)
        lay.setSpacing(6)
        self._chips: dict[str, QLabel] = {}
        from PySide6.QtWidgets import QScrollArea
        self._scroll = QScrollArea(self)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet('QScrollArea { background: transparent; border: none; }')
        self._scroll.viewport().setStyleSheet('background: transparent;')
        self._chip_host = QWidget(self._scroll)
        self._chip_host.setStyleSheet('background: transparent;')
        self._box = QHBoxLayout(self._chip_host)
        self._box.setContentsMargins(0, 0, 0, 0)
        self._box.setAlignment(Qt.AlignLeft)
        self._box.setSpacing(6)
        self._scroll.setWidget(self._chip_host)
        self._scroll.installEventFilter(self)
        lay.addWidget(self._scroll, 1)
        self.btn_more = PushButton('更多文件夹', self)
        self.btn_more.setFixedSize(88, 28)
        self.btn_more.clicked.connect(self.open_more)
        self.btn_more.hide()
        lay.addWidget(self.btn_more)
        self.wave = WaveDots(self)
        self.wave.hide()
        self.lbl_current = QLabel("", self)
        self.lbl_current.setObjectName("currentFile")
        self.lbl_current.setFixedWidth(220)
        self.lbl_current.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.lbl_current.hide()
        lay.addWidget(self.wave)
        lay.addWidget(self.lbl_current)
        self.progress = ProgressBar(self)
        self.progress.setFixedWidth(90)
        self.progress.hide()
        lay.addWidget(self.progress)
        self.lbl_pct = CaptionLabel("", self)
        self.lbl_pct.setFixedWidth(88)
        self.lbl_pct.hide()
        lay.addWidget(self.lbl_pct)

    def rebuild(self):
        """文件夹增删后重建 chips。"""
        while self._box.count():
            item = self._box.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)   # 立即脱离显示：deleteLater 之前旧控件仍会画在原位
                w.deleteLater()
        self._chips.clear()
        roots = self.app.get_roots()
        labels = self.app._root_display_names(roots)
        for r in roots:
            norm_r = af._norm_root(r)
            name = labels.get(norm_r) or Path(norm_r).name or norm_r
            chip = FolderChip(str(r), name, self.app, self._chip_host)
            self._box.addWidget(chip)
            self._chips[norm_r] = chip
        if not roots:
            hint = QLabel("未添加文件夹 —— 点左上「添加文件夹」或把文件夹拖进窗口", self._chip_host)
            hint.setObjectName("folderHint")
            self._box.addWidget(hint)
        self._last_prog_sig = None
        self.update_progress()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'btn_more'):
            self._fit_chips()

    def eventFilter(self, obj, ev):
        if obj is getattr(self, '_scroll', None) and ev.type() == QEvent.Resize:
            if hasattr(self, 'btn_more'):
                self._fit_chips()
        return super().eventFilter(obj, ev)

    def _fit_chips_safe(self):
        try:
            if hasattr(self, 'btn_more') and hasattr(self, '_scroll'):
                self._fit_chips()
        except RuntimeError:
            pass

    def _fit_chips(self):
        chips = list(self._chips.values())
        budget = self._scroll.width() + (100 if self.btn_more.isVisible() else 0)
        widths = [chip.sizeHint().width() + 6 for chip in chips]
        overflow = len(chips) > 3 or sum(widths) > budget
        available = max(0, budget - (100 if overflow else 0))
        used, shown = 0, 0
        for chip, width in zip(chips, widths):
            visible = shown < 3 and (used + width <= available or shown == 0)
            chip.setVisible(visible)
            if visible:
                shown += 1
                used += width
        hidden = len(chips) - shown
        self.btn_more.setText(f'更多 {hidden}')
        self.btn_more.setVisible(hidden > 0)
        self.btn_more.setToolTip(f'查看全部 {len(chips)} 个文件夹的路径与扫描进度')

    def build_more(self):
        from PySide6.QtWidgets import QHeaderView, QTableWidgetItem
        dialog = WorkbenchDialog(self.app)
        dialog.resizable = True
        dialog.preferred_width = 860
        dialog.min_width = 620
        dialog.min_height = 400
        dialog.viewLayout.addWidget(SubtitleLabel('扫描文件夹', dialog))
        dialog.viewLayout.addWidget(CaptionLabel('查看全部来源、扫描进度，或打开和移除文件夹。', dialog))
        table = TableWidget(dialog)
        table.setColumnCount(3)
        table.setHorizontalHeaderLabels(['完整路径', '扫描进度', '操作'])
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        table.setColumnWidth(1, 110)
        table.setColumnWidth(2, 150)
        table.verticalHeader().hide()
        table.setWordWrap(False)
        table.setTextElideMode(Qt.ElideMiddle)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setMinimumHeight(260)
        table.setRowCount(0)

        def _open_row(row_idx, _col=0):
            paths = dialog._paths or []
            if 0 <= row_idx < len(paths):
                p = paths[row_idx]
                if Path(p).exists():
                    QDesktopServices.openUrl(QUrl.fromLocalFile(p))
                else:
                    self.app._toast('文件夹已不存在', ok=False)

        table.cellDoubleClicked.connect(_open_row)
        dialog.table = table
        dialog._paths = None
        dialog.remove_buttons = []
        closed_flag = [False]
        dialog.finished.connect(lambda _r=0: closed_flag.__setitem__(0, True))
        dialog.destroyed.connect(lambda *_: closed_flag.__setitem__(0, True))

        def refresh():
            paths = self.app.get_roots()
            if paths != dialog._paths:
                dialog._paths = list(paths)
                table.setRowCount(len(paths))
                dialog.remove_buttons = []
                for row, path in enumerate(paths):
                    item = QTableWidgetItem(path)
                    item.setToolTip(path)
                    table.setItem(row, 0, item)
                    table.setItem(row, 1, QTableWidgetItem('待扫描'))
                    actions = QWidget(table)
                    actions.setStyleSheet('background: transparent;')
                    layout = QHBoxLayout(actions)
                    layout.setContentsMargins(6, 4, 6, 4)
                    layout.setAlignment(Qt.AlignCenter)
                    layout.setSpacing(6)
                    def _open_folder(_, p=path):
                        if Path(p).exists():
                            QDesktopServices.openUrl(QUrl.fromLocalFile(p))
                        else:
                            self.app._toast('文件夹已不存在', ok=False)

                    def _remove_deferred(_, p=path):
                        # 延后移除，避免在按钮 clicked 回调栈内同步销毁 sender 自身；若弹窗已关闭/销毁则放弃
                        def _do():
                            if closed_flag[0]:
                                return
                            try:
                                self.app.remove_folder(p)
                                refresh()
                            except RuntimeError:
                                pass
                        QTimer.singleShot(0, _do)

                    for text, callback in (
                        ('打开', _open_folder),
                        ('移除', _remove_deferred),
                    ):
                        button = PushButton(text, actions)
                        button.setFixedSize(56, 28)
                        button.clicked.connect(callback)
                        layout.addWidget(button)
                        if text == '移除':
                            dialog.remove_buttons.append(button)
                    table.setCellWidget(row, 2, actions)
                    table.setRowHeight(row, 40)
                if getattr(dialog, '_chrome_built', False):
                    from dialog_ui import refresh_dialog_theme
                    refresh_dialog_theme(dialog)
            if hasattr(dialog, 'empty_label'):
                empty = not paths
                dialog.empty_label.setVisible(empty)
                table.setVisible(not empty)
            busy = self.app._scan_running() or self.app._disposing or self.app._file_busy
            totals_ci = {os.path.normcase(af._norm_root(k)): v for k, v in self.app._folder_totals.items()}
            done_ci = {os.path.normcase(af._norm_root(k)): v for k, v in self.app._folder_done.items()}
            for row, (path, button) in enumerate(zip(paths, dialog.remove_buttons)):
                key = af._norm_root(path)
                key_ci = os.path.normcase(key)
                total = self.app._folder_totals.get(key, totals_ci.get(key_ci))
                count = self.app._folder_done.get(key, done_ci.get(key_ci, 0))
                new_txt = ('待扫描' if total is None else
                           (f'✓ {total}/{total}' if count >= total else f'{count}/{total}'))
                cell = table.item(row, 1)
                if cell is not None and cell.text() != new_txt:
                    cell.setText(new_txt)
                if button.isEnabled() != (not busy):
                    button.setEnabled(not busy)
        dialog.viewLayout.addWidget(table)
        dialog.empty_label = CaptionLabel('当前没有已添加的扫描文件夹。', dialog)
        dialog.empty_label.hide()
        dialog.viewLayout.addWidget(dialog.empty_label)
        dialog.yesButton.hide()
        dialog.cancelButton.setText('关闭')
        dialog.refresh_sources = refresh
        from workbench_ui import style_dialog
        style_dialog(dialog)
        refresh()
        timer = QTimer(dialog)
        timer.setInterval(200)
        timer.timeout.connect(refresh)
        dialog.finished.connect(timer.stop)
        timer.start()
        return dialog

    def open_more(self):
        dialog = self.build_more()
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def update_progress(self):
        # 当前扫描的文件（文件夹 / 文件名），扫描结束清空；取消/暂停优先显示避免残余事件覆盖
        cur_path = getattr(self.app, "_current_file", None)
        cancelling = bool(self.app.cancel.is_set())
        paused = bool(self.app.pause.is_set())
        scanning = self.app._scan_running()
        prev_layout_sig = getattr(self, "_last_prog_sig", None)
        if cancelling and scanning:
            self.wave.stop()
            self.wave.hide()
            self.lbl_current.setText("正在取消…")
            self.lbl_current.setToolTip("")
            self.lbl_current.show()
        elif paused and scanning:
            self.wave.stop()
            self.wave.hide()
            self.lbl_current.setText("已暂停")
            self.lbl_current.setToolTip("")
            self.lbl_current.show()
        elif cur_path and self.app.scan_thread and self.app.scan_thread.is_alive():
            if not self.wave.isVisible():
                self.wave.show()
                self.wave.start()
            root = self.app._current_root or ""
            root_name = (Path(root).name or af._root_label(Path(root))) if root else ""
            fname = Path(cur_path).name
            text = f"正在扫描  {root_name}/{fname}" if root_name else f"正在扫描  {fname}"
            fm = QFontMetrics(self.lbl_current.font())
            self.lbl_current.setText(fm.elidedText(text, Qt.ElideMiddle, self.lbl_current.width() - 8))
            self.lbl_current.setToolTip(str(cur_path))
            self.lbl_current.show()
        else:
            self.wave.stop()
            self.wave.hide()
            self.lbl_current.setText("")
            self.lbl_current.setToolTip("")
            self.lbl_current.hide()

        totals = self.app._folder_totals
        done = self.app._folder_done
        totals_ci = {os.path.normcase(af._norm_root(k)): v for k, v in totals.items()}
        done_ci = {os.path.normcase(af._norm_root(k)): v for k, v in done.items()}
        cur_root_ci = os.path.normcase(af._norm_root(self.app._current_root)) if getattr(self.app, "_current_root", None) else None
        any_total = bool(totals)
        labels = self.app._root_display_names(self.app.get_roots())
        chip_sig = []
        for key, chip in self._chips.items():
            key_ci = os.path.normcase(key)
            total = totals.get(key, totals_ci.get(key_ci))
            d = done.get(key, done_ci.get(key_ci, 0))
            name = labels.get(key) or Path(key).name or key
            if total is None:
                text, is_done = name, False
            elif d >= total:
                text, is_done = f"✓ {name}  {total}", True
            else:
                text, is_done = f"{name}  {d}/{total}", False
            is_active = (not paused and not cancelling and cur_root_ci is not None and key_ci == cur_root_ci
                         and self.app.scan_thread is not None
                         and self.app.scan_thread.is_alive())
            chip.set_state(text, is_done, is_active)
            chip_sig.append((text, is_done))
        # 总进度（扫描中才显示，完成后整组隐藏——100% 常驻是视觉噪音）
        total_all = self.app.total_files
        scanning = self.app._scan_running()
        show_prog = bool(scanning and total_all > 0 and any_total)
        self.progress.setVisible(show_prog)
        self.lbl_pct.setVisible(show_prog)
        if show_prog:
            self.progress.setValue(int(getattr(self.app, "_last_progress", 0) * 100 / max(1, total_all)))
            self.lbl_pct.setText(f'{self.app._last_progress}/{total_all}')
        elif not any_total:
            self.progress.setValue(0)
            self.lbl_pct.setText("")
        cur_sig = (show_prog, self.lbl_current.isVisible(), self.wave.isVisible(), tuple(chip_sig))
        if cur_sig != prev_layout_sig:
            self._last_prog_sig = cur_sig
            self._fit_chips()
            QTimer.singleShot(0, self._fit_chips_safe)


# ================================================================ 标题栏（Windows 风格）
class TitleBar(QWidget):
    """自绘标题栏：左留白可拖拽、品牌正中、右上最小化/最大化/关闭（Windows 习惯）。"""

    def __init__(self, win, parent=None):
        super().__init__(parent)
        self._win = win
        self.setObjectName("titleBar")
        self.setFixedHeight(38)
        self.setAttribute(Qt.WA_StyledBackground, True)
        # 右侧按钮：Windows 顺序 最小化/最大化/关闭，46x30 成组紧贴右边缘
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        # 品牌不走布局：布局只能左对齐，"居中"必须按窗口真实宽度算（见 _place_brand）
        self.logo = QLabel(self)                    # AD 应用图标（标题栏与系统图标同步）
        self.logo.setObjectName("titleLogo")
        self.logo.setFixedSize(16, 16)
        self.logo.setPixmap(app_icon_pixmap(16, self.devicePixelRatioF()))
        self.logo.setStyleSheet("background: transparent;")
        self.logo.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.brand = QLabel("", self)
        self.brand.setObjectName("titleBrand")
        self.brand.setAttribute(Qt.WA_TransparentForMouseEvents)
        lay.addStretch(1)
        self.btn_min = self._mk_btn("—", "最小化")
        self.btn_min.clicked.connect(win.showMinimized)
        self.btn_max = self._mk_btn("☐", "最大化 / 还原")
        self.btn_max.clicked.connect(self._toggle_max)
        self.btn_close = self._mk_btn("✕", "关闭")
        self.btn_close.setObjectName("titleClose")
        self.btn_close.clicked.connect(win.close)
        for b in (self.btn_min, self.btn_max, self.btn_close):
            lay.addWidget(b, 0, Qt.AlignTop)
        self._logo_dpr = float(self.devicePixelRatioF())

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.ScreenChangeInternal, QEvent.DevicePixelRatioChange):
            dpr = max(1.0, float(self.devicePixelRatioF()))
            if abs(dpr - getattr(self, "_logo_dpr", 0.0)) > 0.05 and hasattr(self, "logo"):
                self._logo_dpr = dpr
                self.logo.setPixmap(app_icon_pixmap(16, dpr))
    def _mk_btn(self, text, tip):
        from PySide6.QtWidgets import QPushButton
        b = QPushButton(text, self)
        b.setObjectName("titleBtn")
        b.setFixedSize(46, 30)
        b.setToolTip(tip)
        b.setCursor(Qt.ArrowCursor)
        b.setFocusPolicy(Qt.NoFocus)
        return b

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._place_brand()

    def _place_brand(self):
        """品牌按窗口真实宽度绝对居中（布局的左对齐做不到真正居中），并避让右侧窗口按钮。"""
        if not hasattr(self, "brand"):
            return
        self.brand.adjustSize()
        lw, bw = self.logo.width(), self.brand.width()
        gap = 6
        right_reserved = 46 * 3 + 12
        max_bx = max(12 + lw + gap, self.width() - right_reserved - bw)
        # 品牌文字严格居中，logo 挂在其左侧（整体居中会让文字被 logo 挤偏右）
        bx = min(max_bx, max(12 + lw + gap, (self.width() - bw) // 2))
        ly = (38 - self.logo.height()) // 2
        self.brand.setGeometry(bx, (38 - self.brand.height()) // 2, bw, self.brand.height())
        self.logo.setGeometry(bx - lw - gap, ly, lw, self.logo.height())

    def _toggle_max(self):
        if self._win.isMaximized():
            self._win.showNormal()
            self.btn_max.setText("☐")
        else:
            self._win.showMaximized()
            self.btn_max.setText("❐")

    def mousePressEvent(self, e):
        # 标题栏拖动（用户报"窗口固定死不能移动"：自绘标题栏没实现拖动逻辑，
        # qframelesswindow 不会替我们拖）。最大化时忽略——与双击还原配合。
        if e.button() == Qt.LeftButton:
            self._press_global = e.globalPosition().toPoint()
            self._drag_pos = self._press_global - self._win.frameGeometry().topLeft()
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if e.buttons() & Qt.LeftButton and getattr(self, "_drag_pos", None) is not None:
            cur_pt = e.globalPosition().toPoint()
            press_pt = getattr(self, "_press_global", None)
            if press_pt is not None and (cur_pt - press_pt).manhattanLength() >= 4:
                wh = self._win.windowHandle()
                if wh is not None and wh.startSystemMove():
                    self._drag_pos = None
                    self._press_global = None
                    e.accept()
                    return
            if not self._win.isMaximized():
                self._win.move(cur_pt - self._drag_pos)
                e.accept()
                return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._drag_pos = None
        self._press_global = None
        super().mouseReleaseEvent(e)

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._toggle_max()

    def apply_theme(self, dark, clay, base):
        bg = CDST.c(dark, CDSTT.glass_bar)
        border = CDST.c(dark, CDSTT.glass_rim)
        spec = CDST.c(dark, CDSTT.glass_specular_soft)
        btn_fg = CDST.c(dark, CDSTT.text_2)
        btn_hov = CDST.c(dark, CDSTT.hover)
        self.setStyleSheet(
            f"#titleBar {{ background: {bg}; border-bottom: 1px solid {border}; }}"
            f"#titleBtn, #titleClose {{ background: transparent; border: none; color: {btn_fg};"
            f" font-size: 13px; font-family: 'Segoe UI', 'Microsoft YaHei UI'; }}"
            f"#titleBtn:hover {{ background: {btn_hov}; }}"
            f"#titleClose:hover {{ background: #c42b1c; color: #ffffff; }}")
        self.brand.setStyleSheet(
            'font-family: "Microsoft YaHei UI", "Segoe UI";'
            f"font-size: 13px; font-weight: 600; letter-spacing: 0.3px; color: {base};"
            "background: transparent;")
        self.brand.setText(f'<span style="color:{clay};">广告</span>图过滤')
        self._place_brand()
        # logo 已是 AD 应用图标（构造时 setPixmap），主题无关无需重刷


# ================================================================ CDS 组件
class DisplayLoader(QObject):
    """有界后台解码：最多两个在途请求、一个待处理请求，过期结果不进入界面。"""
    ready = Signal(object)

    def __init__(self, parent):
        super().__init__(parent)
        self.jobs = queue.Queue(maxsize=1)
        self._req_lock = threading.Lock()
        self.generation = 0
        self.stopped = False
        self._threads = [threading.Thread(target=self._work, daemon=True) for _ in range(2)]
        for t in self._threads:
            t.start()

    def request(self, path, max_dim):
        with self._req_lock:
            self.generation += 1
            while True:
                try:
                    self.jobs.get_nowait()
                except queue.Empty:
                    break
            try:
                self.jobs.put_nowait((self.generation, path, max_dim))
            except queue.Full:
                pass
            return self.generation

    def cancel(self):
        with self._req_lock:
            self.generation += 1
            while True:
                try:
                    self.jobs.get_nowait()
                except queue.Empty:
                    break

    def stop(self):
        self.stopped = True
        self.cancel()
        for t in getattr(self, "_threads", ()):
            if t.is_alive():
                t.join(timeout=0.2)

    def _work(self):
        while not self.stopped:
            try:
                generation, path, max_dim = self.jobs.get(timeout=.05)
            except queue.Empty:
                continue
            if generation != self.generation or self.stopped:
                continue
            try:
                image, original = af.load_display_image(Path(path), max_dim)
                raw = image._rgb_arr if hasattr(image, "_rgb_arr") else image.tobytes()
                qimg = QImage(raw, image.width, image.height, image.width * 3, QImage.Format_RGB888).convertToFormat(QImage.Format_RGB32)
                result = (generation, path, qimg, image.width, image.height, original, max_dim is None, '')
            except Exception as e:
                result = (generation, path, None, 0, 0, (0, 0), False, str(e))
            if generation == self.generation and not self.stopped:
                try:
                    self.ready.emit(result)
                except RuntimeError:
                    return


class Lightbox(QWidget):
    """画廊查看器（按 CDS 逆向物理常数）：
    - 暗色 backdrop（rgba(11,11,11,0.94)）
    - 滚轮缩放：scale *= exp(-deltaY * 0.01)，以光标为不动锚点
    - 拖拽平移（4px 死区过滤手抖）
    - 双击：1.0 ↔ 1.25 切换；scale <= 1.05 吸附回 1.0
    - ← / → 切换前后图；Esc 关闭
    - 底部信息条：文件名 + 判定 + 分数 + 原因
    """
    SNAP_UNDER = 1.05
    DBL_SCALE = 1.25
    WHEEL_FACTOR = 0.002
    DEAD_ZONE = 4

    def __init__(self, app, path, parent=None):
        super().__init__(parent, Qt.Window | Qt.FramelessWindowHint)
        self.app = app
        self.path = path
        self.setMouseTracking(True)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self._pix = None
        self._fit_w = self._fit_h = 0.0
        self.scale = 1.0
        self.tx = self.ty = 0.0
        self._drag_start = None
        self._dragging = False
        self._drag_tx0 = self._drag_ty0 = 0.0
        self._press_nav_dir = 0
        self._hover_close = False
        self._hover_nav = 0
        self._enter = 1.0   # 入场动画进度（showEvent 里从 0 渐到 1）
        self._controls_visible = True
        self._clean_hint_until = 0.0
        self._clean_hint_timer = QTimer(self)
        self._clean_hint_timer.setSingleShot(True)
        self._clean_hint_timer.timeout.connect(self.update)
        self._top_glass_pix = None
        self._bot_glass_pix = None
        self._loader = DisplayLoader(self)
        self._loader.ready.connect(self._loaded)
        self._original_size = (0, 0)
        self._full_loaded = self._full_pending = self._full_failed = False
        self._load(path)
        # 底部右侧：图内直接处置按钮（A 标广告 / K 保留），跟随当前激活主题色盘
        self.btn_ad = QPushButton("标记广告 (A)", self)
        self.btn_ad.setCursor(Qt.PointingHandCursor)
        self.btn_ad.setFocusPolicy(Qt.NoFocus)
        self.btn_ad.clicked.connect(lambda: self._mark(True))
        self._sync_mark_btn()
        self.btn_keep = QPushButton("保留 (K)", self)
        self.btn_keep.setCursor(Qt.PointingHandCursor)
        self.btn_keep.setFocusPolicy(Qt.NoFocus)
        self.btn_keep.setStyleSheet(
            "QPushButton { background: rgba(255,255,255,0.14); color: #f5f5f5;"
            " border: 1px solid rgba(255,255,255,0.24);"
            " border-radius: 8px; padding: 6px 14px; font-size: 12px; outline: none; }"
            "QPushButton:hover { background: rgba(255,255,255,0.24); }")
        self.btn_keep.clicked.connect(lambda: self._mark(False))
        self.btn_clean = QPushButton('纯净查看 (F)', self)
        self.btn_clean.setCursor(Qt.PointingHandCursor)
        self.btn_clean.setFocusPolicy(Qt.NoFocus)
        self.btn_clean.setStyleSheet(self.btn_keep.styleSheet())
        self.btn_clean.clicked.connect(self.toggle_controls)
        # 先对齐主窗口几何，再刷新主题抓取真实玻璃底图与按钮位置
        if parent is not None:
            self.setGeometry(parent.geometry())
        self.refresh_theme()
        self._place_mark_btns()
        self.setFocusPolicy(Qt.StrongFocus)
        self.show()
        self._play_enter()

    def _play_enter(self, duration=250):
        """入场：backdrop 200ms 淡入 + 内容 scale-in（CDS lightbox 关键帧）。"""
        from PySide6.QtCore import QPropertyAnimation, QEasingCurve
        anim = getattr(self, "_enter_anim", None)
        if anim is not None:
            anim.stop()
        else:
            anim = QPropertyAnimation(self, b"enter", self)
            anim.setEasingCurve(QEasingCurve.OutCubic)
            anim.valueChanged.connect(lambda _v: self.update())
            self._enter_anim = anim
        self._enter = 0.0
        anim.setDuration(duration)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.start()

    def get_enter(self):
        return self._enter

    def set_enter(self, v):
        self._enter = v
        self.update()

    enter = Property(float, get_enter, set_enter)

    def refresh_theme(self):
        if not hasattr(self, "btn_ad"):
            return
        ar, ag, ab = CDST.accent_rgb(True)
        ad_fg = CDST.c(True, CDSTT.text_on_clay)
        ad_hov = CDST.c(True, CDST.CLAY_HOVER)
        self.btn_ad.setStyleSheet(
            f"QPushButton {{ background: qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 {ad_hov},stop:1 rgba({ar},{ag},{ab},0.96));"
            f" color: {ad_fg}; border: 1px solid rgba({ar},{ag},{ab},0.96);"
            f" border-radius: 8px; padding: 6px 14px; font-size: 12px; font-weight: 600; outline: none; }}"
            f"QPushButton:hover {{ background: {ad_hov}; border-color: {ad_hov}; }}")
        self._capture_chrome_glass()
        self.update()

    def _capture_chrome_glass(self):
        """对主窗口顶/底边缘做轻量模糊折射抓帧，赋予 Lightbox 控制条均匀柔和透光感。"""
        host = self.parentWidget()
        if host is None or not host.isVisible() or self.width() <= 60 or self.height() <= 140:
            self._top_glass_pix = self._bot_glass_pix = None
            return
        try:
            top_img = GE.capture_backdrop(host, QRect(0, 0, self.width(), 58))
            bot_img = GE.capture_backdrop(host, QRect(0, max(0, self.height() - 62), self.width(), 62))
            tint = QColor(18, 19, 24, 214)
            self._top_glass_pix = GE.blur_and_refract(
                top_img, radius=20.0, saturate=1.18, refract_px=2.0, tint=tint, corner_radius=0.0
            ) if not top_img.isNull() else None
            self._bot_glass_pix = GE.blur_and_refract(
                bot_img, radius=20.0, saturate=1.18, refract_px=2.0, tint=tint, corner_radius=0.0
            ) if not bot_img.isNull() else None
        except Exception:
            self._top_glass_pix = self._bot_glass_pix = None

    def _current_list_index(self):
        items = self.app.model.items
        if not items:
            return None
        cached = getattr(self, "_cur_idx_cache", None)
        if cached is not None and 0 <= cached < len(items) and items[cached]["path"] == self.path:
            return cached
        idx = next((i for i, x in enumerate(items) if x["path"] == self.path), None)
        self._cur_idx_cache = idx
        return idx

    def _can_nav(self, delta: int) -> bool:
        items = self.app.model.items
        if not items:
            return False
        idx = self._current_list_index()
        return idx is not None and 0 <= idx + delta < len(items)

    def _sync_mark_btn(self):
        busy = bool(self.app._scan_running() or self.app._disposing or self.app._file_busy)
        if hasattr(self, "btn_ad"):
            checked = self.path in getattr(self.app, "checked", ())
            self.btn_ad.setText("✓ 已标广告 (A)" if checked else "标记广告 (A)")
            self.btn_ad.setEnabled(not busy)
        if hasattr(self, "btn_keep"):
            self.btn_keep.setEnabled(not busy)

    def _load(self, path):
        self.path = path
        self._cur_idx_cache = None
        self.setWindowTitle(f'大图查看 · {Path(path).name}')
        self._pix = None
        self._original_size = (0, 0)
        self._full_loaded = self._full_pending = self._full_failed = False
        self._load_error = None
        self._loader.request(path, 2400)
        self.scale = 1.0
        self.tx = self.ty = 0.0
        self._sync_mark_btn()
        self.update()

    def _loaded(self, result):
        generation, path, data, w, h, original, full, error = result
        if generation != self._loader.generation or path != self.path:
            return
        self._full_pending = False
        if data is not None:
            qimg = data if isinstance(data, QImage) else QImage(data, w, h, w * 3, QImage.Format_RGB888).copy()
            self._pix = QPixmap.fromImage(qimg)
            self._original_size = original
            self._full_loaded = full or (w, h) == original
            self._full_failed = False
        elif self._pix is not None:
            # 原图按需加载失败时标记终止，避免 _ensure_detail 陷入无限重试和 Toast 轰炸
            self._full_failed = True
            self.app._toast('原始图片加载失败：' + error, ok=False)
            self.update()
            return
        else:
            self._load_error = error
        self._fit()
        self._ensure_detail()
        self.update()

    def _ensure_detail(self):
        if not self._pix or self._full_loaded or self._full_pending or self._full_failed:
            return
        dpr = self.devicePixelRatioF()
        if self._fit_w*self.scale*dpr > self._pix.width() or self._fit_h*self.scale*dpr > self._pix.height():
            self._full_pending = True
            self._loader.request(self.path, None)

    def closeEvent(self, event):
        self._loader.stop()
        if getattr(self.app, "_big_win", None) is self:
            self.app._big_win = None
        app = self.app
        super().closeEvent(event)
        try:
            if app is not None and app.isVisible() and QApplication.activeModalWidget() is None and hasattr(app, "grid"):
                app.grid.setFocus(Qt.OtherFocusReason)
        except RuntimeError:
            pass

    def _it(self):
        if hasattr(self.app, "_get_item"):
            return self.app._get_item(self.path)
        return next((x for x in self.app.items if x["path"] == self.path), None)

    def _place_mark_btns(self):
        y = self.height() - 46
        w_ad, w_keep = 132, 84
        self.btn_keep.setGeometry(self.width() - 18 - w_keep, y, w_keep, 32)
        self.btn_ad.setGeometry(self.width() - 18 - w_keep - 10 - w_ad, y, w_ad, 32)
        self.btn_ad.raise_()
        self.btn_keep.raise_()
        self.btn_clean.setGeometry(self.width() - 180, 14, 120, 30)
        self.btn_clean.raise_()

    def toggle_controls(self):
        self._controls_visible = not self._controls_visible
        for button in (self.btn_ad, self.btn_keep, self.btn_clean):
            button.setVisible(self._controls_visible)
        if not self._controls_visible:
            self._clean_hint_until = time.monotonic() + 1.8
            self._clean_hint_timer.start(1850)
        else:
            self._clean_hint_until = 0.0
            self._clean_hint_timer.stop()
        self._clamp_translate()
        self._ensure_detail()
        self.update()

    def contextMenuEvent(self, event):
        menu = GE.create_glass_menu(self, True, menu_cls=QMenu)
        busy = self.app._scan_running() or self.app._disposing or self.app._file_busy
        checked = self.path in getattr(self.app, "checked", ())
        act_ad = menu.addAction("取消标记广告 (A)" if checked else "标记广告 (A)", lambda: self._mark(True))
        act_keep = menu.addAction("本次保留 (K)", lambda: self._mark(False))
        act_ad.setEnabled(not busy)
        act_keep.setEnabled(not busy)
        def _reveal():
            p = Path(self.path)
            if p.parent.exists():
                if os.name == 'nt' and p.exists():
                    norm_p = os.path.normpath(str(p))
                    if not any(ch in norm_p for ch in ('"', '\n', '\r')):
                        subprocess.Popen(f'explorer.exe /select,"{norm_p}"')
                        return
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(p.parent)))
        menu.addAction("在资源管理器中定位", _reveal)
        menu.addSeparator()
        menu.addAction("复位缩放 (0)", self._reset_zoom)
        menu.addAction("恢复工具栏 (F)" if not self._controls_visible else "纯净查看 (F)", self.toggle_controls)
        menu.addAction("退出大图 (Esc)", self.close)
        menu.exec(event.globalPos())

    def _reset_zoom(self):
        self.scale, self.tx, self.ty = 1.0, 0.0, 0.0
        self._clamp_translate()
        self.setCursor(Qt.ArrowCursor)
        self.update()

    def _image_rect(self):
        """工具栏和翻页热区之外的图片视口；纯净模式使用整个窗口。"""
        if not self._controls_visible:
            return self.rect()
        return QRect(52, 66, max(1, self.width() - 104), max(1, self.height() - 136))

    def _mark(self, as_ad):
        if self.app._scan_running() or self.app._disposing or self.app._file_busy:
            self.app._toast('当前任务完成后才能修改标记', ok=False)
            return
        old_path = self.path
        if as_ad:
            currently_checked = old_path in getattr(self.app, "checked", ())
            self.app.mark_path(old_path, not currently_checked, toggle_check=True)
            try:
                if not self.isVisible():
                    return
                if self.path == old_path and not any(it.get("path") == old_path for it in self.app.model.items):
                    if not self._nav_nearest():
                        self.close()
                    return
                self._sync_mark_btn()
                self.update()
            except RuntimeError:
                pass
            return
        self.app.mark_path(old_path, False)
        # 若主窗 _sync_lightbox 已切到下一张或关闭，不再重复翻页跳图
        try:
            if not self.isVisible() or self.path != old_path:
                return
            self._sync_mark_btn()
            self.update()
            # 独立未挂载 Lightbox：保留 = 移出结果列表，自动跳到下一张，没有则关闭
            if not self._nav(1) and not self._nav(-1):
                self.close()
        except RuntimeError:
            pass

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if hasattr(self, "btn_ad"):
            self._place_mark_btns()
            self._clamp_translate()
            self._ensure_detail()
            self._capture_chrome_glass()

    def _fit(self):
        if not self._pix or self._pix.isNull():
            return
        viewport = self._image_rect()
        vw, vh = viewport.width(), viewport.height()
        iw, ih = self._pix.width(), self._pix.height()
        s = min(vw / iw, vh / ih)
        self._fit_w, self._fit_h = iw * s, ih * s

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        # backdrop（入场前 200ms 淡入：alpha 按 enter*1.25 截断到 1）
        p.fillRect(self.rect(), QColor(11, 11, 11, int(240 * min(1.0, self._enter * 1.25))))
        if not self._pix or self._pix.isNull():
            p.setPen(QColor("#a3a3a3"))
            err_msg = f'无法加载图片\n{self._load_error}' if self._load_error else '正在加载图片…'
            p.drawText(self.rect().adjusted(48, 72, -48, -72), Qt.AlignCenter | Qt.TextWordWrap, err_msg)
            self._draw_chrome(p)
            return
        self._fit()
        viewport = self._image_rect()
        cx = viewport.x() + viewport.width() / 2 + self.tx
        cy = viewport.y() + viewport.height() / 2 + self.ty
        p.save()
        p.setClipRect(viewport)
        p.translate(cx, cy)
        # 内容入场（250ms scale 0.92→1 + 渐显，官方 lightbox-content-in）
        es = 0.92 + 0.08 * self._enter
        p.setOpacity(max(0.0, min(1.0, self._enter * 1.2)))
        p.scale(self.scale * es, self.scale * es)
        p.drawPixmap(QRectF(-self._fit_w / 2, -self._fit_h / 2, self._fit_w, self._fit_h),
                     self._pix, QRectF(self._pix.rect()))
        p.restore()
        p.setOpacity(1.0)
        self._draw_chrome(p)

    def _draw_chrome(self, p):
        """顶部液态玻璃栏 + 右上关闭；底部磨砂证据胶囊与左右翻页玻璃圆钮。"""
        if not self._controls_visible:
            if time.monotonic() < getattr(self, "_clean_hint_until", 0.0):
                hint_txt = "纯净查看 · 按 F 恢复工具栏 · Esc 退出"
                f = QFont("Microsoft YaHei UI")
                f.setPixelSize(12)
                fm = QFontMetrics(f)
                tw = fm.horizontalAdvance(hint_txt) + 28
                hr = QRectF((self.width() - tw) * 0.5, 18, tw, 30)
                p.setPen(QPen(QColor(255, 255, 255, 70), 1.0))
                p.setBrush(QColor(20, 22, 26, 200))
                p.drawRoundedRect(hr, 15.0, 15.0)
                p.setFont(f)
                p.setPen(QColor("#f5f5f5"))
                p.drawText(hr, Qt.AlignCenter, hint_txt)
            return
        it = self._it()
        name = Path(self.path).name
        top_r = QRectF(0, 0, self.width(), 58)
        bot_r = QRectF(0, self.height() - 62, self.width(), 62)

        # 顶栏与底栏真实模糊折射玻璃层（严格位于 _image_rect 之外）
        p.setPen(Qt.NoPen)
        if self._top_glass_pix is not None and not self._top_glass_pix.isNull():
            p.drawPixmap(top_r.toRect(), self._top_glass_pix)
        else:
            p.setBrush(QColor(22, 22, 26, 220))
            p.drawRect(top_r)
        p.setPen(QPen(QColor(255, 255, 255, 42), 1.0))
        p.drawLine(0, 57, self.width(), 57)

        p.setPen(Qt.NoPen)
        if self._bot_glass_pix is not None and not self._bot_glass_pix.isNull():
            p.drawPixmap(bot_r.toRect(), self._bot_glass_pix)
        else:
            p.setBrush(QColor(22, 22, 26, 220))
            p.drawRect(bot_r)
        p.setPen(QPen(QColor(255, 255, 255, 48), 1.0))
        p.drawLine(0, self.height() - 62, self.width(), self.height() - 62)

        # 顶部左：文件名（固定像素字号，避免系统字体放大导致上下两行碰撞裁切）
        name_w = max(60, self.width() - 220)
        p.setPen(QColor("#f2f0ec"))
        f_title = QFont("Microsoft YaHei UI")
        f_title.setPixelSize(13)
        f_title.setWeight(QFont.DemiBold)
        p.setFont(f_title)
        p.drawText(QRect(20, 9, name_w, 24), Qt.AlignLeft | Qt.AlignVCenter,
                   QFontMetrics(f_title).elidedText(name, Qt.ElideMiddle, name_w))
        items = self.app.model.items
        cur_idx = self._current_list_index()
        page_prefix = f'{cur_idx + 1} / {len(items)}   ·   ' if cur_idx is not None else ''
        sub_txt = f'{page_prefix}缩放 {self.scale:.0%}   ·   ← → 切换   ·   +/- 缩放   ·   0 复位   ·   F 纯净查看   ·   Esc 关闭'
        p.setPen(QColor('#b4afa6'))
        f_sub = QFont('Microsoft YaHei UI')
        f_sub.setPixelSize(11)
        p.setFont(f_sub)
        sub_w = max(80, self.width() - 210)
        p.drawText(QRect(20, 32, sub_w, 18), Qt.AlignLeft | Qt.AlignVCenter,
                   QFontMetrics(f_sub).elidedText(sub_txt, Qt.ElideRight, sub_w))
        # 右上：磨砂玻璃关闭按钮（含 hover 高亮）
        cr = QRectF(self.width() - 46, 14, 30, 30)
        p.setBrush(QColor(255, 255, 255, 48 if self._hover_close else 22))
        p.setPen(QPen(QColor(255, 255, 255, 195 if self._hover_close else 120), 1.2))
        p.drawRoundedRect(cr, 9.0, 9.0)
        p.setPen(QPen(QColor(255, 255, 255, 235 if self._hover_close else 190), 1.5))
        p.drawLine(QPointF(cr.left() + 9, cr.top() + 9), QPointF(cr.right() - 9, cr.bottom() - 9))
        p.drawLine(QPointF(cr.right() - 9, cr.top() + 9), QPointF(cr.left() + 9, cr.bottom() - 9))
        # 底部证据液态玻璃胶囊
        if it:
            verdict = VERDICT_TEXT.get(it["verdict"], it["verdict"])
            score = it.get("score", 0)
            reason_parts = []
            for h in it.get("reasons", []):
                lbl = h.get("label", "")
                det = h.get("detail", "")
                if h.get("type") == "qr" and det and det not in lbl:
                    reason_parts.append(f"{lbl}（{det}）")
                elif lbl:
                    reason_parts.append(lbl)
            reasons = "; ".join(reason_parts)
            line = f"{verdict} · {score:.0f} 分"
            if reasons:
                line += f"  |  {reasons}"
            max_pill_w = max(80, self.width() - 278)
            badge_font = QFont("Microsoft YaHei UI")
            badge_font.setPixelSize(12)
            fm = QFontMetrics(badge_font)
            txt = fm.elidedText(line, Qt.ElideMiddle, max(80, max_pill_w - 32))
            tw = min(max_pill_w, fm.horizontalAdvance(txt) + 32)
            bx = 18
            pill = QRectF(bx, self.height() - 46, tw, 32)
            p.setPen(QPen(QColor(255, 255, 255, 58), 1.0))
            p.setBrush(QColor(255, 255, 255, 24))
            p.drawRoundedRect(pill, 16.0, 16.0)
            p.setPen(QColor("#f5f5f5"))
            p.setFont(badge_font)
            p.drawText(pill, Qt.AlignCenter, txt)
        # 左右磨砂玻璃翻页圆钮（严格置于 52px 热区内，尖点朝外）
        mid_y = self.height() // 2
        for x, d in ((26, -1), (self.width() - 26, 1)):
            can = self._can_nav(d)
            hov = can and (self._hover_nav == d)
            btn_r = QRectF(x - 18, mid_y - 18, 36, 36)
            p.setBrush(QColor(255, 255, 255, 54 if hov else (22 if can else 8)))
            p.setPen(QPen(QColor(255, 255, 255, 165 if hov else (68 if can else 24)), 1.0))
            p.drawEllipse(btn_r)
            p.setBrush(Qt.NoBrush)
            alpha = 240 if hov else (175 if can else 46)
            p.setPen(QPen(QColor(255, 255, 255, alpha), 2.0))
            tip_x = x + (-4 if d < 0 else 4)
            tail_x = x + (3 if d < 0 else -3)
            p.drawLine(tail_x, mid_y - 7, tip_x, mid_y)
            p.drawLine(tail_x, mid_y + 7, tip_x, mid_y)

    def wheelEvent(self, e):
        if not self._pix or self._pix.isNull() or not self._image_rect().contains(int(e.position().x()), int(e.position().y())):
            return
        import math
        self._fit()
        # Qt angleDelta().y() 向上滚为正（放大）、向下滚为负（缩小）
        factor = math.exp(max(-6, min(6, e.angleDelta().y() * self.WHEEL_FACTOR)))
        old = self.scale
        max_scale = max(2.0,
                        self._original_size[0] / max(1e-6, self._fit_w),
                        self._original_size[1] / max(1e-6, self._fit_h))
        self.scale = max(0.5, min(max_scale * 1.2, self.scale * factor))
        if 0.96 < self.scale < self.SNAP_UNDER and ((old > 1.0 and factor < 1.0) or (old < 1.0 and factor > 1.0)):
            self.scale = 1.0
        # 光标锚点（以指针位置为不动点）
        pos = e.position()
        viewport = self._image_rect()
        cx, cy = viewport.x() + viewport.width() / 2, viewport.y() + viewport.height() / 2
        ox, oy = pos.x() - cx, pos.y() - cy
        c = self.scale / old if old else 1
        self.tx = ox - (ox - self.tx) * c
        self.ty = oy - (oy - self.ty) * c
        self._clamp_translate()
        self._ensure_detail()
        self.update()

    def _clamp_translate(self):
        self._fit()
        viewport = self._image_rect()
        max_tx = max(0.0, (self._fit_w * self.scale - viewport.width()) / 2)
        max_ty = max(0.0, (self._fit_h * self.scale - viewport.height()) / 2)
        self.tx = max(-max_tx, min(max_tx, self.tx))
        self.ty = max(-max_ty, min(max_ty, self.ty))

    def _can_pan(self) -> bool:
        if not self._pix or self._pix.isNull() or self.scale <= 1.0:
            return False
        self._fit()
        viewport = self._image_rect()
        return (self._fit_w * self.scale > viewport.width() + 1.0
                or self._fit_h * self.scale > viewport.height() + 1.0)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            pt = e.position().toPoint()
            # 关闭按钮
            if self._controls_visible and QRect(self.width() - 46, 14, 30, 30).contains(pt):
                self.close()
                return
            self._press_nav_dir = 0
            if self._controls_visible and self._image_rect().top() <= pt.y() <= self._image_rect().bottom():
                if pt.x() < 52:
                    self._press_nav_dir = -1
                    return
                if pt.x() > self.width() - 52:
                    self._press_nav_dir = 1
                    return
            if not self._image_rect().contains(pt) or not self._can_pan():
                return
            self._drag_start = e.position()
            self._drag_tx0, self._drag_ty0 = self.tx, self.ty
            self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, e):
        if self._drag_start is None:
            pt = e.position().toPoint()
            can_pan = self._can_pan()
            if self._controls_visible:
                in_close = QRect(self.width() - 46, 14, 30, 30).contains(pt)
                in_left = self._image_rect().top() <= pt.y() <= self._image_rect().bottom() and pt.x() < 52
                in_right = self._image_rect().top() <= pt.y() <= self._image_rect().bottom() and pt.x() > self.width() - 52
                new_nav = -1 if in_left else (1 if in_right else 0)
                if in_close != self._hover_close or new_nav != self._hover_nav:
                    self._hover_close = in_close
                    self._hover_nav = new_nav
                    self.update()
                in_nav = (in_left and self._can_nav(-1)) or (in_right and self._can_nav(1))
                if in_close or in_nav:
                    self.setCursor(Qt.PointingHandCursor)
                elif can_pan and self._image_rect().contains(pt):
                    self.setCursor(Qt.OpenHandCursor)
                else:
                    self.setCursor(Qt.ArrowCursor)
            else:
                self.setCursor(Qt.OpenHandCursor if (can_pan and self._image_rect().contains(pt)) else Qt.ArrowCursor)
            return
        d = e.position() - self._drag_start
        if not self._dragging and (d.x() ** 2 + d.y() ** 2) ** 0.5 < self.DEAD_ZONE:
            return  # 4px 死区
        self._dragging = True
        self.setCursor(Qt.ClosedHandCursor)
        self.tx = self._drag_tx0 + d.x()
        self.ty = self._drag_ty0 + d.y()
        self._clamp_translate()
        self.update()

    def mouseReleaseEvent(self, e):
        press_dir = self._press_nav_dir
        self._press_nav_dir = 0
        if (e.button() == Qt.LeftButton and self._controls_visible and not self._dragging
                and press_dir != 0
                and self._image_rect().top() <= e.position().y() <= self._image_rect().bottom()):
            # 仅当按下与松开位于同一侧翻页热区且未拖拽时翻页，防止误触
            x = e.position().x()
            if press_dir == -1 and x < 52:
                self._nav(-1)
            elif press_dir == 1 and x > self.width() - 52:
                self._nav(1)
        self._drag_start = None
        self._dragging = False
        if self._can_pan() and self._image_rect().contains(e.position().toPoint()):
            self.setCursor(Qt.OpenHandCursor)
        else:
            self.setCursor(Qt.ArrowCursor)

    def mouseDoubleClickEvent(self, e):
        pos = e.position()
        x, y = pos.x(), pos.y()
        # 左右箭头热区（左 52px / 右 52px）内连点视为连续快速翻页，绝不吞击也不触发缩放
        if (self._controls_visible and self._image_rect().top() <= y <= self._image_rect().bottom()
                and (x < 52 or x > self.width() - 52)):
            self._nav(-1 if x < 52 else 1)
            return
        if not self._pix or self._pix.isNull() or not self._image_rect().contains(int(x), int(y)):
            return
        viewport = self._image_rect()
        cx, cy = viewport.x() + viewport.width() / 2, viewport.y() + viewport.height() / 2
        ox, oy = pos.x() - cx, pos.y() - cy
        if self.scale > 1.0:
            self.scale, self.tx, self.ty = 1.0, 0.0, 0.0
        else:
            old = self.scale
            self.scale = self.DBL_SCALE
            c = self.scale / old
            self.tx = ox - (ox - self.tx) * c
            self.ty = oy - (oy - self.ty) * c
            self._clamp_translate()
        self._ensure_detail()
        self.update()

    def _nav(self, delta):
        items = self.app.model.items
        if not items:
            return False
        # 切换图片时轻量重放入场（80ms 快速淡入）
        idx = next((i for i, x in enumerate(items) if x["path"] == self.path), None)
        if idx is None:
            # 当前图已被移出列表（如刚点"保留"）：从锚点附近继续
            return self._nav_nearest()
        new_idx = idx + delta
        if new_idx < 0 or new_idx >= len(items):
            # 已在首/末张：**不重载、不重放入场动画**（原来 clamp 后会重新
            # _load 同一张 + 播入场 → 用户报"最后一张后画面跳动/重复加载"）
            return False
        idx = new_idx
        self.app.grid.setCurrentIndex(self.app.model.index(idx, 0))
        self._load(items[idx]["path"])
        self._play_enter(80)
        return True

    def _nav_nearest(self):
        items = self.app.model.items
        if not items:
            return False
        idx = self.app.grid.currentIndex().row()
        idx = max(0, min(len(items) - 1, idx))
        self.app.grid.setCurrentIndex(self.app.model.index(idx, 0))
        self._load(items[idx]["path"])
        self._play_enter(80)
        return True

    def _step_zoom(self, factor: float):
        if not self._pix or self._pix.isNull():
            return
        self._fit()
        old = self.scale
        max_scale = max(2.0,
                        self._original_size[0] / max(1e-6, self._fit_w),
                        self._original_size[1] / max(1e-6, self._fit_h))
        self.scale = max(0.5, min(max_scale * 1.2, old * factor))
        if 0.96 < self.scale < self.SNAP_UNDER and ((old > 1.0 and factor < 1.0) or (old < 1.0 and factor > 1.0)):
            self.scale = 1.0
        c = self.scale / old if old else 1.0
        self.tx *= c
        self.ty *= c
        self._clamp_translate()
        self._ensure_detail()
        self.update()

    def keyPressEvent(self, e):
        k = e.key()
        raw_mods = e.modifiers() if hasattr(e, "modifiers") else Qt.NoModifier
        mods = raw_mods & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier)
        if mods:
            if (mods != Qt.ControlModifier
                    or k not in (Qt.Key_Plus, Qt.Key_Equal, Qt.Key_Minus, Qt.Key_Underscore, Qt.Key_0)):
                super().keyPressEvent(e)
                return
        handled = True
        if k == Qt.Key_Escape:
            self.close()
        elif k in (Qt.Key_Left, Qt.Key_PageUp):
            self._nav(-1)
        elif k in (Qt.Key_Right, Qt.Key_PageDown):
            self._nav(1)
        elif k == Qt.Key_Home:
            items = self.app.model.items
            if items and self.path != items[0]["path"]:
                self.app.grid.setCurrentIndex(self.app.model.index(0, 0))
                self._load(items[0]["path"])
                self._play_enter(80)
        elif k == Qt.Key_End:
            items = self.app.model.items
            if items and self.path != items[-1]["path"]:
                last = len(items) - 1
                self.app.grid.setCurrentIndex(self.app.model.index(last, 0))
                self._load(items[last]["path"])
                self._play_enter(80)
        elif k in (Qt.Key_A, Qt.Key_Space):
            self._mark(True)
        elif k == Qt.Key_K:
            self._mark(False)
        elif k == Qt.Key_F:
            self.toggle_controls()
        elif k in (Qt.Key_Plus, Qt.Key_Equal):
            self._step_zoom(1.25)
        elif k in (Qt.Key_Minus, Qt.Key_Underscore):
            self._step_zoom(1 / 1.25)
        elif k == Qt.Key_0:
            self._reset_zoom()
        else:
            handled = False
        if handled and hasattr(e, 'accept'):
            e.accept()
        elif not handled:
            super().keyPressEvent(e)


class _SegButton(QPushButton):
    """分段按钮：同步支持外部 setChecked(True) / isChecked() 契约。"""

    def __init__(self, label, seg, idx, parent=None):
        super().__init__(label, parent)
        self._seg = seg
        self._seg_idx = idx

    def isChecked(self):
        return self._seg.index() == self._seg_idx

    def setChecked(self, checked):
        if checked:
            self._seg.set_index(self._seg_idx, animate=False)


class Segmented(QWidget):
    """处置方式分段控件：与顶部分段器统一的 8px 圆角轨道 + 6px 滑动指示器。"""

    valueChanged = Signal(int)

    def __init__(self, options, parent=None):
        super().__init__(parent)
        self._options = options
        self._index = 0
        self.setFixedHeight(32)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(3, 3, 3, 3)
        lay.setSpacing(2)
        self._btns = []
        for i, (label, _val) in enumerate(options):
            b = _SegButton(label, self, i, self)
            b.setFlat(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setCheckable(False)
            b.setFixedHeight(26)
            b.setFocusPolicy(Qt.NoFocus)
            b.clicked.connect(lambda _c=False, i=i: self.set_index(i))
            self._btns.append(b)
            lay.addWidget(b, 1)
        from workbench_ui import _GlassTrackIndicator
        self._indicator = _GlassTrackIndicator(self, radius=6.0)
        self._indicator.setObjectName("segIndicator")
        self._indicator.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._indicator.lower()
        self.setAttribute(Qt.WA_StyledBackground, False)
        self._apply_style()
        self._position_indicator(animate=False)

    def paintEvent(self, _event):
        d = isDarkTheme()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rf = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(GE.parse_color(CDST.c(d, CDSTT.border_soft)), 1.0))
        p.setBrush(GE.parse_color(CDST.c(d, CDSTT.seg_track)))
        p.drawRoundedRect(rf, 8.0, 8.0)

    def _apply_style(self):
        d = isDarkTheme()
        fg_a = CDST.c(d, CDSTT.danger if self._index == 2 else CDSTT.text)
        txt = CDST.c(d, CDSTT.text)
        txt2 = CDST.c(d, CDSTT.text_2)
        hov = CDST.c(d, CDSTT.hover)
        self.setStyleSheet("Segmented { background: transparent; border: none; }")
        qss_a = (
            f"QPushButton {{ background: transparent; border: none; outline: none; color: {fg_a};"
            f" font-family: 'Microsoft YaHei UI'; font-size: 12px; font-weight: 600; padding: 0 10px; border-radius: 6px; }}"
        )
        qss_n = (
            f"QPushButton {{ background: transparent; border: none; outline: none; color: {txt2};"
            f" font-family: 'Microsoft YaHei UI'; font-size: 12px; font-weight: 400; padding: 0 10px; border-radius: 6px; }}"
            f"QPushButton:hover {{ background: {hov}; color: {txt}; }}"
        )
        for i, b in enumerate(self._btns):
            want = (i == self._index)
            b.setProperty("active", want)
            b.setStyleSheet(qss_a if want else qss_n)
        if hasattr(self, "_indicator"):
            self._indicator.set_style_state(d, "danger" if self._index == 2 else "gray")
        self.update()

    def set_index(self, i, animate=True):
        if i == self._index:
            return
        self._index = i
        self._position_indicator(animate)
        self.valueChanged.emit(i)

    def index(self):
        return self._index

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._position_indicator(animate=False)

    def showEvent(self, e):
        super().showEvent(e)
        self._position_indicator(animate=False)

    def _position_indicator(self, animate=True):
        n = len(self._btns)
        if not n or self.width() <= 0:
            return
        if self.layout() is not None:
            self.layout().activate()
        target = self._btns[self._index].geometry()
        if target.width() <= 0 or target.height() <= 0:
            w = (self.width() - 6) / n
            target = QRect(int(3 + self._index * w), 3, max(1, int(w)), max(1, self.height() - 6))
        from PySide6.QtCore import QPropertyAnimation, QEasingCurve
        slide = getattr(self, "_slide", None)
        if slide is not None:
            try:
                slide.stop()
            except RuntimeError:
                pass
            self._slide = None
        if animate and self.isVisible() and self._indicator.geometry().width() > 0:
            self._slide = QPropertyAnimation(self._indicator, b"geometry", self)
            self._slide.setDuration(220)
            self._slide.setEasingCurve(QEasingCurve.OutCubic)
            self._slide.setStartValue(self._indicator.geometry())
            self._slide.setEndValue(target)
            self._slide.finished.connect(lambda: setattr(self, "_slide", None))
            self._slide.start()
        else:
            self._indicator.setGeometry(target)
        self._indicator.lower()
        self._apply_style()

    def refresh_theme(self):
        self._position_indicator(animate=False)


class WaveDots(QWidget):
    """思考三点波浪（CDS timeline-quiet-dots）：1.9s 周期、3px 点、相位差 0.15s、
    轨迹 y +2 → -2.5 → 0、透明度按关键帧分段。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(26, 14)
        self._t0 = time.monotonic()
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(lambda: self.update())

    def start(self):
        self._t0 = time.monotonic()
        self._timer.start()
        self.update()

    def stop(self):
        self._timer.stop()
        self.update()

    @staticmethod
    def _interp(ph):
        """官方关键帧：0-8% op0/y+2；22% op1/y-2.5；36-70% op1/y0；90-100% op0/y0。"""
        if ph < 0.08:
            return 0.0, 2.0
        if ph < 0.22:
            k = (ph - 0.08) / 0.14
            return k, 2.0 - 4.5 * k
        if ph < 0.36:
            k = (ph - 0.22) / 0.14
            return 1.0, -2.5 + 2.5 * k
        if ph < 0.70:
            return 1.0, 0.0
        if ph < 0.90:
            return 1.0 - (ph - 0.70) / 0.20, 0.0
        return 0.0, 0.0

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        c = _qc(CDST.c(isDarkTheme(), CDSTT.clay))
        now = time.monotonic()
        for i in range(3):
            ph = ((now - self._t0) % 1.9) / 1.9
            ph_i = (ph - i * (0.15 / 1.9)) % 1.0
            op, dy = self._interp(ph_i)
            col = QColor(c)
            col.setAlpha(int(255 * max(0.0, min(1.0, op))))
            p.setBrush(col)
            cy = 7 + dy
            p.drawEllipse(4 + i * 8, int(cy - 1.5), 3, 3)


class ScrollFade(QWidget):
    """滚动渐隐遮罩（CDS 7 档非线性 alpha 阶梯，贴合人眼幂律，外缘实底向内平滑归零）。"""

    STOPS = [(0.00, 0.000), (0.15, 0.051), (0.30, 0.149), (0.45, 0.302),
             (0.60, 0.502), (0.75, 0.702), (0.87, 0.851), (1.00, 1.000)]

    def __init__(self, edge, parent=None):
        super().__init__(parent)
        self._edge = edge  # "top" | "bottom"
        self.setFixedHeight(28)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_StyledBackground, False)

    def paintEvent(self, _e):
        dark = isDarkTheme()
        base = GE.parse_color(CDST.c(dark, CDSTT.root_bg))
        p = QPainter(self)
        p.setPen(Qt.NoPen)
        if self._edge == "top":
            g = QLinearGradient(0, self.height(), 0, 0)  # 内侧(透明) -> 顶缘(柔和渐隐)
        else:
            g = QLinearGradient(0, 0, 0, self.height())  # 内侧(透明) -> 底缘(柔和渐隐)
        for pos, a in self.STOPS:
            c = QColor(base)
            c.setAlphaF(a * 0.62)
            g.setColorAt(pos, c)
        p.fillRect(self.rect(), QBrush(g))


class StatusDot(QWidget):
    """6px 状态指示灯：ready 常亮陶土 / running 呼吸（3s）/ error 红。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(10, 10)
        self._state = "ready"
        self._t = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(66)
        self._timer.timeout.connect(self._tick)

    def set_state(self, s):
        if s == self._state:
            if s == "running" and not self._timer.isActive():
                self._timer.start()
            return
        self._state = s
        if s == "running":
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
            self._t = 0.0
        self.update()

    def _tick(self):
        self._t += 0.066 / 3.0  # 3s 周期
        self.update()

    def paintEvent(self, _e):
        import math
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        d = isDarkTheme()
        # 语义色：running=橙(品牌动作) done=绿 error=红 warn=琥珀 ready=灰
        if self._state == "error":
            c, r = _qc(CDST.c(d, CDSTT.danger)), 3.0
        elif self._state == "done":
            c, r = _qc(CDST.c(d, CDSTT.ok)), 3.0
        elif self._state == "warn":
            c, r = _qc(CDST.c(d, CDSTT.warn)), 3.0
        elif self._state == "running":
            c = _qc(CDST.c(d, CDSTT.clay))
            # clay 呼吸：scale 0.86 → 1.0、亮度 0.96 → 1.06
            ph = (math.sin(self._t * 2 * math.pi) + 1) / 2
            r = 3.0 * (0.86 + 0.14 * ph)
            h, s, v, a = c.getHsvF()
            c = QColor.fromHsvF(h, s, min(1.0, v * (0.96 + 0.10 * ph)), a)
        else:
            c, r = _qc(CDST.c(d, CDSTT.text_3)), 3.0
        p.setBrush(c)
        p.drawEllipse(int(5 - r), int(5 - r), int(r * 2), int(r * 2))


# ================================================================ 主窗口
class App(FramelessWindow):

    def __init__(self, cfg):
        from workbench_ui import configure_fonts
        configure_fonts()
        super().__init__()
        self.setObjectName("mainWindow")
        self._command_shortcut = QShortcut(QKeySequence('Ctrl+K'), self)
        self._command_shortcut.activated.connect(self.open_palette)
        self._undo_shortcut = QShortcut(QKeySequence('Ctrl+Z'), self)
        self._undo_shortcut.activated.connect(self._shortcut_undo)
        self.cfg = cfg
        self.theme = cfg.get("ui_theme", "light")
        self.palette_name = CDST.set_palette(cfg.get("ui_palette", CDST.DEFAULT_PALETTE))
        self.density = cfg.get("ui_density", CDST.DEFAULT_DENSITY)
        if self.density not in CDST.DENSITIES:
            self.density = CDST.DEFAULT_DENSITY
        setThemeColor(CDST.c(self.theme == "dark", CDSTT.clay))
        setTheme(Theme.DARK if self.theme == "dark" else Theme.LIGHT)
        scr = self.screen().availableGeometry() if self.screen() else None
        self.resize(min(1500, scr.width() - 80) if scr else 1460,
                    min(940, scr.height() - 100) if scr else 920)
        self.setMinimumSize(min(1080, max(820, scr.width()-32)) if scr else 1080,
                            min(680, max(460, scr.height()-32)) if scr else 680)
        if scr is not None:
            # 窗口居中（默认 pop 位置可能出现在屏幕右下，遮挡正在用的内容）
            self.move(scr.x() + (scr.width() - self.width()) // 2,
                      scr.y() + (scr.height() - self.height()) // 2)
        self._titlebar = TitleBar(self)
        self.setTitleBar(self._titlebar)
        self.setAcceptDrops(True)

        self.items: list = []
        self._item_by_path: dict = {}
        self.checked: set = set()
        self._selected_only = False
        self._filters_before_selected = None
        self._scan_outcome = None
        self._had_review_hits = False
        self._reason_keys = set()
        self.similar_groups: list = []
        self._sim_map: dict = {}
        self._disposing = False
        self._quarantine_override = None  # 测试注入临时隔离区，生产默认策略不变
        self._scan_generation = 0
        self._sim_generation = 0
        self._sim_cancel = threading.Event()
        self._sim_thread = None
        self._dispose_thread = None
        self._quarantine_thread = None
        self._hdlg = None
        self._undo_scan_id = None
        self._last_sort_flush_ts = 0.0
        self._last_scan_id = None
        self._scan_enable = {}
        self._scan_roots_snapshot = []
        self._folder_clean_counts: dict[str, int] = {}
        self._clean_counts_lock = threading.Lock()
        self._poll_burst_scheduled = False
        self._closing = False
        self._file_busy = False
        self._cached_count = 0
        self.scan_q = queue.Queue()
        self.cancel = threading.Event()
        self.scan_thread = None
        self._scan_active = False
        self.pause = threading.Event()
        self.total_files = 0
        self._pix = None
        self._preview_loader = DisplayLoader(self)
        self._preview_loader.ready.connect(self._preview_loaded)
        self._review_totals = {v: 0 for v in ('ad', 'suspect', 'error')}
        self._preview_path = None
        self._pending_preview = None
        self._pending_rows: list = []
        self._folder_totals: dict = {}
        self._folder_done: dict = {}
        self._last_progress = 0
        self._current_file = None
        self._current_root = None
        self._dim_cache: dict[str, tuple[int, int]] = {}
        self._big_win = None
        self._cache = None  # run_gui 注入；直接构造 App 时为 None，扫描前防御
        self._roots = []   # 不记忆上次的文件夹：每次启动从空列表开始
        self._undo_batch = None   # (quarantine_root, [src_paths]) 上一次隔离处置
        self._undo_dsts = None    # 与 _undo_batch 对应的精确隔离目标路径，避免按 src 误还原历史批次

        self.thumbs = ThumbCache()
        self.model = ResultModel()
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(160)
        self._preview_timer.timeout.connect(self._flush_preview)
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(250)
        self._resize_timer.timeout.connect(self._reload_preview_for_size)

        self._band_dragging = False
        self._band_content_start = None
        self._build()
        self._glass_tracker = GE.install_pointer_tracker(self)
        if hasattr(self, "grid"):
            self.grid.verticalScrollBar().valueChanged.connect(self._sync_grid_hover)
        self._apply_theme()
        # 缩略图到达合并刷新：每张都 viewport.update() 会在滚动/加载时打成重绘风暴
        self._thumb_dirty = False
        self._thumb_timer = QTimer(self)
        self._thumb_timer.setSingleShot(True)
        self._thumb_timer.setInterval(150)
        self._thumb_timer.timeout.connect(self._flush_thumb_update)
        self.thumbs.ready.connect(self._on_thumb_ready)
        # 骨架扫光驱动：仅重绘仍在加载缩略图的可见卡片局部区域（避免 20fps 全视口重绘风暴）
        self._sweep_timer = QTimer(self)
        self._sweep_timer.setInterval(50)
        self._sweep_timer.timeout.connect(self._tick_sweep)
        self.thumbs.pendingChanged.connect(lambda _n: self._sync_sweep_timer())
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll_queue)
        self._timer.start(120)
        self.refresh()

    # ---------- 主题 ----------
    def paintEvent(self, _e):
        d = (self.theme == 'dark')
        p = QPainter(self)
        GE.paint_ambient_canvas(p, self.rect(), d)

    def _apply_theme(self):
        """统一主题引擎驱动的 QSS：全部表面、边框与强调色均由当前激活色盘动态生成，四边单色无毛边。"""
        d = self.theme == 'dark'
        setThemeColor(CDST.c(d, CDSTT.clay))
        GE.apply_window_glass(self, d, backdrop=False)
        TT = CDSTT
        bdr = CDST.c(d, TT.border)
        bdr_soft = CDST.c(d, TT.border_soft)
        txt = CDST.c(d, TT.text)
        txt2 = CDST.c(d, TT.text_2)
        txt3 = CDST.c(d, TT.text_3)
        clay = CDST.c(d, TT.clay)
        clay_fill = CDST.c(d, TT.clay_fill)
        clay_edge = CDST.c(d, TT.border_clay)
        glass_card = CDST.c(d, TT.glass_card)
        ok_fg, ok_fill, ok_edge = CDST.sem(d, "ok")
        sb = CDST.c(d, TT.scrollbar)
        sb_h = CDST.c(d, TT.scrollbar_hover)

        self.setStyleSheet(f"""
            #mainWindow {{ background: transparent; }}
            #topBar {{ background: transparent; border: none; }}
            #bottomBar {{ background: transparent; border: none; }}
            #footerBar {{ background: transparent; border: none; }}
            #filterBar {{ background: transparent; border: none; }}
            #detailPanel {{ background: transparent; border: none; }}
            #sectionTitle {{ color: {txt}; font-size: 20px; font-weight: 600; }}
            #detailFilename {{ color: {txt}; font-size: 13px; font-weight: 600; background: transparent; }}
            #detailPath {{ color: {txt2}; font-size: 11px; background: transparent; }}
            #workbenchSplitter::handle {{ background: {CDST.c(d, TT.border)}; }}
            #grid {{ background: transparent; border: none; }}
            #detailHead {{ background: transparent; border-bottom: 1px solid {bdr_soft}; }}
            #gridWrap {{ background: transparent; }}
            #folderBar {{ background: transparent; border: none; }}
            #previewCanvas {{ background: {glass_card};
                border: 1px solid {bdr};
                border-radius: {CDST.R_CARD}px; color: {txt3}; }}
            #vsep {{ background: {bdr}; }}
            #folderChip {{ background: {glass_card}; border: 1px solid {bdr};
                border-radius: {CDST.R_SM}px; }}
            #folderChip QLabel {{ background: transparent; color: {txt2}; font-size: 12px; }}
            #folderChip QToolButton {{
                border: none; background: transparent; color: {txt3};
                font-size: 11px; border-radius: {CDST.R_SM}px; outline: none;
            }}
            #folderChip QToolButton:hover {{ color: {clay}; background: {clay_fill}; }}
            #folderChip QToolButton:disabled {{ color: transparent; }}
            #folderChip[done="true"] {{ background: {ok_fill}; border: 1px solid {ok_edge}; }}
            #folderChip[done="true"] QLabel {{ color: {ok_fg}; }}
            #folderChip[active="true"] {{ border: 1px solid {clay_edge}; background: {clay_fill}; }}
            #folderChip[active="true"] QLabel {{ color: {clay}; }}
            #folderHint {{ color: {txt3}; font-size: 12px; background: transparent; }}
            #currentFile {{ color: {txt2}; font-size: 12px; background: transparent; }}
            QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px 1px; }}
            QScrollBar::handle:vertical {{ background: {sb}; border-radius: 4px; min-height: 40px; }}
            QScrollBar::handle:vertical:hover {{ background: {sb_h}; }}
            QScrollBar:horizontal {{ background: transparent; height: 8px; margin: 1px 2px; }}
            QScrollBar::handle:horizontal {{ background: {sb}; border-radius: 4px; min-width: 40px; }}
            QScrollBar::handle:horizontal:hover {{ background: {sb_h}; }}
            QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
            QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
            {GE.glass_menu_qss(d)}
            {GE.glass_tooltip_qss(d)}
        """)
        self._apply_brand_style()
        self._apply_info_bg()
        if getattr(self, "delegate", None) is not None:
            self.delegate.dark = d
        if hasattr(self, "log"):
            self._apply_log_bg()
        if hasattr(self, "seg_disposal"):
            self.seg_disposal.refresh_theme()
        if hasattr(self, "verdict_tabs"):
            self.verdict_tabs.refresh_theme()
        if hasattr(self, "density_tabs"):
            self.density_tabs.refresh_theme()
        if hasattr(self, "lm"):
            self.lm.refresh_theme(d)
        if hasattr(self, "_empty"):
            self._empty.refresh_theme(d)
        try:
            from cds_widgets import CDSToast
            for toast in list(CDSToast._stack):
                try:
                    if toast.parent() is self:
                        toast.refresh_theme(d)
                except RuntimeError:
                    continue
        except Exception:
            pass
        self._dispose_css = None
        self._status_pill_key = None
        self._detail_badge_key = None
        self._apply_selection_palette()
        if hasattr(self, "status_pill"):
            self._apply_styles()
        for fade_name in ("_fade_top", "_fade_bottom"):
            fw = getattr(self, fade_name, None)
            if fw is not None:
                fw.update()
        self._sync_lightbox(theme_changed=True)
        self.update()

    def _sync_lightbox(self, *, theme_changed=False):
        bw = getattr(self, "_big_win", None)
        if bw is None:
            return
        try:
            if not bw.isVisible():
                return
            if theme_changed and hasattr(bw, "refresh_theme"):
                bw.refresh_theme()
            if len(self._item_by_path) != len(self.items):
                self._rebuild_item_index()
            missing_global = bw.path not in self._item_by_path
            missing_visible = not any(it.get("path") == bw.path for it in self.model.items)
            if missing_global or missing_visible:
                if not bw._nav_nearest():
                    bw.close()
                return
            bw._sync_mark_btn()
            bw.update()
        except RuntimeError:
            self._big_win = None

    def _save_config_safe(self) -> bool:
        try:
            af.save_config(self.cfg)
            return True
        except OSError as exc:
            self._toast(f'保存配置失败：{exc}', ok=False)
            return False

    def set_palette(self, palette_id: str, *, save: bool = True):
        """切换主题色盘（液态暖瓷 / 冰晶晴空 / 清岚玉露 / 星际曜黑）。"""
        prev_overlay = getattr(self, "_theme_overlay", None)
        if prev_overlay is not None:
            self._theme_overlay = None
            try:
                prev_overlay.hide()
                prev_overlay.deleteLater()
            except RuntimeError:
                pass
        key = CDST.set_palette(palette_id)
        self.palette_name = key
        self.cfg["ui_palette"] = key
        if save:
            self._save_config_safe()
        self._apply_theme()
        palette = getattr(self, "_palette", None)
        if palette is not None:
            try:
                if palette.isVisible():
                    palette.refresh_theme(self.theme == "dark")
            except RuntimeError:
                self._palette = None
        if hasattr(self, "grid"):
            self.grid.viewport().update()
            self.grid.doItemsLayout()
        return self

    def set_density(self, density_id: str, *, save: bool = True):
        """切换卡片网格密度（紧凑 / 标准 / 大图）。"""
        key = density_id if density_id in CDST.DENSITIES else CDST.DEFAULT_DENSITY
        self.density = key
        self.cfg["ui_density"] = key
        if save:
            self._save_config_safe()
        spec = CDST.density_spec(key)
        if hasattr(self, "delegate"):
            self.delegate.set_density(key)
        if hasattr(self, "grid"):
            self.grid.setGridSize(QSize(spec["grid_w"], spec["grid_h"]))
            self.grid.doItemsLayout()
            self.grid.viewport().update()
        if hasattr(self, "density_tabs"):
            self.density_tabs.set_density(key)
        return self

    def _apply_brand_style(self):
        # 品牌在 TitleBar 内置（双色字 + 主题同步）
        clay = CDST.c(isDarkTheme(), CDSTT.clay)
        base = CDST.c(isDarkTheme(), CDSTT.text)
        self._titlebar.apply_theme(isDarkTheme(), clay, base)

    def _apply_log_bg(self):
        from qfluentwidgets import setCustomStyleSheet
        d = isDarkTheme()
        qss = (f"TextEdit {{ background: {CDST.c(d, CDSTT.glass_bar)};"
               f" border-top: 1px solid {CDST.c(d, CDSTT.glass_rim)};"
               f" color: {CDST.c(d, CDSTT.text_2)}; }}")
        setCustomStyleSheet(self.log, qss, qss)

    def _apply_info_bg(self):
        d = isDarkTheme()
        qss = (f"TextEdit {{ background: {CDST.c(d, CDSTT.glass_card)};"
               f" border: 1px solid {CDST.c(d, CDSTT.border)};"
               f" border-radius: {CDST.R_PANEL}px; color: {CDST.c(d, CDSTT.text_2)}; }}")
        setCustomStyleSheet(self.info, qss, qss)

    # ---------- 工具条零件 ----------
    @staticmethod
    def _vsep(parent, h=16):
        """1px 发丝竖分隔（CDS：容器内部只用单向发丝，不用双向描边）"""
        f = QFrame(parent)
        f.setObjectName("vsep")
        f.setFrameShape(QFrame.NoFrame)
        f.setFixedSize(1, h)
        return f

    # 状态语义：文本关键词 → 语义角色（决定胶囊底色 / 文字色 / 指示灯色）
    _STATUS_RULES = (
        ("ok", ("扫描完成", "处置完成", "恢复完成", "已选中", "已导出")),
        ("warn", ("暂停", "已取消", "取消中", "未发现")),
        ("danger", ("失败", "出错", "错误", "异常")),
        ("clay", ("正在", "收集", "扫描中", "预处理", "继续", "处置中")),
    )
    _DOT_BY_ROLE = {"ok": "done", "warn": "warn", "danger": "error",
                    "clay": "running", "gray": "ready"}

    def set_status(self, text, role=None):
        """设置状态文本并按语义着色（替代裸 status.setText）。"""
        self.status.setText(text)
        if role is None:
            role = "gray"
            if "失败" in text:
                role = "danger" if ("0 张成功" in text or "成功" not in text) else "warn"
            else:
                for r, keys in self._STATUS_RULES:
                    if any(k in text for k in keys):
                        role = r
                        break
        self._status_role = role
        self._paint_status_pill()
        return self

    def _paint_status_pill(self):
        d = isDarkTheme()
        role = getattr(self, "_status_role", "gray")
        pal = CDST.get_palette()
        key = (d, pal, role)
        if getattr(self, "_status_pill_key", None) != key:
            self._status_pill_key = key
            fg, fill, edge = CDST.sem(d, role)
            # 22px 高徽标使用 10px 圆角（<= 11px）与四边单色边框，避免 Qt 退化为直角方框
            self.status_pill.setStyleSheet(
                f"#statusPill {{ background: {fill}; border: 1px solid {edge};"
                f" border-radius: {CDST.R_PILL}px; }}")
            self.status.setStyleSheet(f"color: {fg}; background: transparent;")
        self.dot.set_state(self._DOT_BY_ROLE.get(role, "ready"))

    def toggle_theme(self):
        # 若上一次切换动画尚未结束，先移除旧遮罩，避免把半透明残影截进新图
        prev_overlay = getattr(self, "_theme_overlay", None)
        if prev_overlay is not None:
            try:
                prev_overlay.hide()
                prev_overlay.deleteLater()
            except RuntimeError:
                pass
            self._theme_overlay = None
        # —— 主题切换 cross-fade：先抓旧画面，切换后旧画面渐隐、新主题透出 ——
        dpr = max(1.0, float(self.devicePixelRatioF()))
        old_img = QImage(int(round(self.width() * dpr)), int(round(self.height() * dpr)),
                         QImage.Format_ARGB32_Premultiplied)
        old_img.setDevicePixelRatio(dpr)
        old_img.fill(Qt.transparent)
        self.render(old_img)
        old_pix = QPixmap.fromImage(old_img.copy())
        old_pix.setDevicePixelRatio(dpr)
        new = Theme.LIGHT if isDarkTheme() else Theme.DARK
        setTheme(new)
        self.theme = "dark" if new == Theme.DARK else "light"
        self.cfg["ui_theme"] = self.theme
        self._save_config_safe()
        self._apply_theme()
        palette = getattr(self, "_palette", None)
        if palette is not None:
            try:
                if palette.isVisible():
                    palette.refresh_theme(self.theme == "dark")
            except RuntimeError:
                self._palette = None
        # 卡片徽章/选中环等 delegate 自绘内容：doItemsLayout 强制全部 item 重排重绘
        self.grid.viewport().update()
        self.grid.doItemsLayout()
        # 覆盖层：旧主题截图，360ms 平滑淡出（InOutCubic，双方向都柔和）
        from PySide6.QtCore import QPropertyAnimation, QEasingCurve
        overlay = QLabel(self)
        overlay.setPixmap(old_pix)
        overlay.setGeometry(0, 0, self.width(), self.height())
        overlay.setAttribute(Qt.WA_TransparentForMouseEvents)
        overlay.show()
        overlay.raise_()
        self._theme_overlay = overlay
        eff = QGraphicsOpacityEffect(overlay)
        eff.setOpacity(1.0)
        overlay.setGraphicsEffect(eff)
        anim = QPropertyAnimation(eff, b"opacity", overlay)
        anim.setStartValue(1.0)
        anim.setEndValue(0.0)
        anim.setDuration(360)
        anim.setEasingCurve(QEasingCurve.InOutCubic)
        def _finish():
            if getattr(self, "_theme_overlay", None) is overlay:
                self._theme_overlay = None
            overlay.deleteLater()
        anim.finished.connect(_finish)
        anim.start(QPropertyAnimation.DeleteWhenStopped)
        return self

    # ---------- UI ----------
    def _build(self):
        from workbench_ui import build_workbench
        build_workbench(self)

    def _apply_styles(self):
        """统一 8px 圆角按钮语言，四边单色描边零毛边，图标与文字颜色严格同步。"""
        d = isDarkTheme()
        TT = CDSTT
        txt = CDST.c(d, TT.text)
        txt2 = CDST.c(d, TT.text_2)
        on = CDST.c(d, TT.text_on_clay)
        clay = CDST.c(d, TT.clay)
        clay_h = CDST.c(d, CDST.CLAY_HOVER)
        hov = CDST.c(d, TT.hover)
        bdr = CDST.c(d, TT.border)
        glass_inp = CDST.c(d, TT.seg_track) if d else "rgba(255,255,255,0.88)"
        btn_bg = "rgba(255,255,255,0.06)" if d else "rgba(255,255,255,0.82)"
        dis_bg = "rgba(255,255,255,0.05)" if d else "rgba(28,24,20,0.05)"
        dis_fg = "rgba(255,255,255,0.32)" if d else "rgba(28,24,20,0.34)"
        dang_fg, dang_fill, dang_edge = CDST.sem(d, "danger")
        dang_top = GE.parse_color(dang_fg).lighter(112).name()
        ok_fg, ok_fill, ok_edge = CDST.sem(d, "ok")
        _, gray_fill, gray_edge = CDST.sem(d, "gray")

        # 主题主动作按钮（开始扫描）
        primary = (f"""PrimaryPushButton {{
            background: {clay};
            border: 1px solid {clay};
            border-radius: {CDST.R_LG}px; padding: 5px 16px; color: {on}; font-weight: 600; outline: none; }}
            PrimaryPushButton:hover {{ background: {clay_h}; border-color: {clay_h}; }}
            PrimaryPushButton:pressed {{ background: {clay}; border-color: {clay}; }}
            PrimaryPushButton:disabled {{ background: {dis_bg}; color: {dis_fg}; border-color: {bdr}; }}""")
        # 语义红宝石实底（执行处置：删除模式）
        danger = (f"""PrimaryPushButton {{
            background: {dang_fg};
            border: 1px solid {dang_fg};
            border-radius: {CDST.R_LG}px; padding: 5px 16px; color: #ffffff; font-weight: 600; outline: none; }}
            PrimaryPushButton:hover {{ background: {dang_top}; border-color: {dang_top}; }}
            PrimaryPushButton:pressed {{ background: {dang_fg}; border-color: {dang_fg}; }}
            PrimaryPushButton:disabled {{ background: {dis_bg}; color: {dis_fg}; border-color: {bdr}; }}""")
        # 中性透明工具栏按钮（次要动作）
        trans = (f"""TransparentPushButton {{ background: transparent; border: 1px solid transparent;
            border-radius: {CDST.R_LG}px; padding: 5px 10px; color: {txt2}; outline: none; }}
            TransparentPushButton:hover {{ background: {hov}; color: {txt}; }}
            TransparentPushButton:checked {{ background: {CDST.c(d, TT.clay_fill)}; border: 1px solid {CDST.c(d, TT.border_clay)}; color: {clay}; font-weight: 600; }}
            TransparentPushButton:disabled {{ color: {dis_fg}; }}""")
        # 底部状态栏紧凑按钮（24px 高，留足上下呼吸边距）
        footer_btn = (f"""TransparentPushButton {{ background: transparent; border: 1px solid transparent;
            border-radius: {CDST.R_SM}px; padding: 0 9px; color: {txt2}; font-size: 12px; outline: none; }}
            TransparentPushButton:hover {{ background: {hov}; color: {txt}; }}
            TransparentPushButton:checked {{ background: {CDST.c(d, TT.clay_fill)}; border: 1px solid {CDST.c(d, TT.border_clay)}; color: {clay}; font-weight: 600; }}
            TransparentPushButton:disabled {{ color: {dis_fg}; }}""")
        # 统一语义/中性描边次要按钮（详情面板「标记广告」「本次保留」「大图」及「更多」统一形态）
        def outline(fg, fill, edge):
            return (f"""PushButton {{ background: {btn_bg};
            border: 1px solid {edge};
            border-radius: {CDST.R_LG}px; padding: 5px 12px; color: {fg}; font-weight: 500; outline: none; }}
            PushButton:hover {{ background: {fill}; border-color: {edge}; }}
            PushButton:pressed {{ background: {fill}; }}
            PushButton:disabled {{ background: transparent; color: {dis_fg}; border-color: {bdr}; }}""")
        # 统一 8px 圆角输入控件（SearchLineEdit 右侧保留 58px 避让清除+搜索按钮，防长文本遮字）
        inp = (f"""ComboBox, SearchLineEdit {{ background: {glass_inp};
            border: 1px solid {bdr};
            border-radius: {CDST.R_LG}px; padding: 4px 10px; color: {txt}; outline: none; }}
            SearchLineEdit {{ padding: 4px 58px 4px 10px; }}
            ComboBox {{ padding: 4px 28px 4px 10px; }}
            ComboBox:hover, SearchLineEdit:hover {{ border-color: {gray_edge}; }}
            ComboBox:focus, SearchLineEdit:focus {{ border-color: {clay}; background: {CDST.c(d, TT.glass_card)}; }}
            ComboBox::drop-down {{ border: none; width: 24px; }}""")
        prog = (f"""ProgressBar {{ background: {gray_fill}; border: none; border-radius: 3px;
            height: 4px; min-height: 4px; max-height: 4px; }}
            ProgressBar::chunk {{ background: {clay}; border-radius: 3px; }}""")

        setCustomStyleSheet(self.btn_scan, primary, primary)
        GE.set_primary_button_icon_colors(self.btn_scan, on, dis_fg)
        is_del = self._current_disposal() == 'delete'
        disposal_css = danger if is_del else primary
        setCustomStyleSheet(self.btn_dispose, disposal_css, disposal_css)
        GE.set_primary_button_icon_colors(self.btn_dispose, '#ffffff' if is_del else on, dis_fg)
        for w in (self.btn_add, self.btn_cancel, self.btn_restore,
                  self.btn_undo, self.btn_pause,
                  self.btn_rules, self.btn_cfg, self.btn_history, self.btn_compare, self.btn_export,
                  self.btn_theme, self.btn_palette, self.btn_prev, self.btn_next,
                  self.btn_all, self.btn_invert, self.btn_clear, self.btn_similar,
                  self.btn_about, self.btn_more_actions, self.btn_reset_filters):
            setCustomStyleSheet(w, trans, trans)
        for w in (self.btn_openq, self.btn_log):
            setCustomStyleSheet(w, footer_btn, footer_btn)
        sel_bg_idle = CDST.c(d, TT.seg_track) if d else "rgba(255,255,255,0.82)"
        sel_btn_css = (f"""TransparentPushButton {{ background: {sel_bg_idle};
            border: 1px solid {bdr};
            border-radius: 7px; padding: 0 8px; margin: 0; color: {clay}; font-size: 11px; font-weight: 600; outline: none; }}
            TransparentPushButton:hover {{ background: {CDST.c(d, TT.clay_fill)}; border-color: {CDST.c(d, TT.border_clay)}; color: {clay}; }}
            TransparentPushButton:checked {{ background: {clay};
                border: 1px solid {clay}; color: {on}; font-weight: 600; }}
            TransparentPushButton:checked:hover {{ background: {clay_h}; border-color: {clay_h}; color: {on}; }}""")
        setCustomStyleSheet(self.btn_selected, sel_btn_css, sel_btn_css)
        more_css = outline(txt, hov, bdr)
        if hasattr(self, "folder_bar") and hasattr(self.folder_bar, "btn_more"):
            setCustomStyleSheet(self.folder_bar.btn_more, more_css, more_css)
        mk = outline(dang_fg, dang_fill, dang_edge)
        kp = outline(ok_fg, ok_fill, ok_edge)
        setCustomStyleSheet(self.btn_mark, mk, mk)
        setCustomStyleSheet(self.btn_keep, kp, kp)
        setCustomStyleSheet(self.btn_big, outline(txt, hov, bdr), outline(txt, hov, bdr))
        for w in (self.f_verdict, self.f_reason, self.f_search, self.f_sort):
            setCustomStyleSheet(w, inp, inp)
        setCustomStyleSheet(self.progress, prog, prog)
        self._paint_chrome(d)

    def _paint_chrome(self, d=None):
        """工具条分隔线、标签、预览画布、状态胶囊、计数药丸的主题同步。"""
        d = isDarkTheme() if d is None else d
        TT = CDSTT
        bdr = CDST.c(d, TT.border)
        txt2 = CDST.c(d, TT.text_2)
        txt3 = CDST.c(d, TT.text_3)
        glass_card = CDST.c(d, TT.glass_card)
        self.detail_scroll.setStyleSheet('QScrollArea#detailScroll { background: transparent; border: none; }')
        self.detail_scroll.viewport().setStyleSheet('background: transparent;')
        self.detail_scroll.widget().setStyleSheet('QWidget#detailBody { background: transparent; }')
        for w in self.findChildren(QFrame, "vsep"):
            w.setStyleSheet(f"background: {bdr};")
        for name in ("lbl_disposal",):
            w = getattr(self, name, None)
            if w is not None:
                w.setStyleSheet(f"color: {txt2}; background: transparent;")
        pv = getattr(self, "preview", None)
        if pv is not None:
            pv.setStyleSheet(
                f"#previewCanvas {{ background: {glass_card};"
                f" border: 1px solid {bdr};"
                f" border-radius: {CDST.R_CARD}px; color: {txt3}; }}")
        db = getattr(self, "detail_badge", None)
        if db is not None:
            cur = self._current_item()
            if cur:
                self._refresh_detail_text(cur)
            else:
                db.setText("未选中")
                db.setFixedHeight(26)
                db.setAlignment(Qt.AlignCenter)
                db.setStyleSheet(f"#detailBadge {{ {CDST.glass_pill_qss(d, 'gray', radius=12)} }}")
        self._paint_status_pill()
        self._update_count_label()

    # ---------- 网格交互 ----------
    def _sync_grid_overlays(self):
        if getattr(self, "_empty", None) is not None and hasattr(self, "grid"):
            self._empty.setGeometry(self.grid.geometry())
        if hasattr(self, "grid") and hasattr(self, "_fade_top") and hasattr(self, "_fade_bottom"):
            vp = self.grid.viewport()
            fh = self._fade_top.height() or 28
            self._fade_top.setGeometry(0, 0, vp.width(), fh)
            self._fade_bottom.setGeometry(0, max(0, vp.height() - fh), vp.width(), fh)
            self._sync_fade_visibility()

    def _shortcut_undo(self):
        if QApplication.activeModalWidget() is not None:
            return
        palette = getattr(self, "_palette", None)
        if palette is not None:
            try:
                if palette.isVisible():
                    return
            except RuntimeError:
                self._palette = None
        fw = QApplication.focusWidget()
        from PySide6.QtWidgets import QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox
        if isinstance(fw, (QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox)):
            return
        if hasattr(self, "btn_undo") and self.btn_undo.isEnabled():
            self.undo_disposal()

    def eventFilter(self, obj, ev):
        if getattr(self, "_band_release_guard", False) and ev.type() == QEvent.MouseButtonRelease:
            self._disarm_band_release_guard()
            if getattr(self, "_sel_band", None) is not None:
                self._band_start = None
                self._band_content_start = None
                self._band_dragging = False
                self._band_press_idx = QModelIndex()
                self._sel_band.hide()
        g = getattr(self, "grid", None)
        if g is not None and obj is g.viewport():
            t = ev.type()
            if t == QEvent.Resize:
                self._sync_grid_overlays()
            elif t in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick) and ev.button() == Qt.LeftButton:
                pt = ev.position().toPoint()
                idx = self.grid.indexAt(pt)
                if idx.isValid():
                    vr = self.grid.visualRect(idx)
                    # 与卡片左上角对齐圆圈一致（+17,+16, 22×22），并留 2~3px 容差覆盖悬停浮起上沿
                    cr = QRect(vr.left() + 14, vr.top() + 12, 26, 26)
                    if cr.contains(pt):
                        self._band_start = None
                        self._band_content_start = None
                        self._band_dragging = False
                        self._band_press_idx = QModelIndex()
                        if getattr(self, "_sel_band", None) is not None:
                            self._sel_band.hide()
                        self.toggle_check(idx.row())
                        return True
                if t == QEvent.MouseButtonPress and getattr(self, "_sel_band", None) is not None:
                    self._band_start = pt
                    self._band_content_start = pt + QPoint(0, g.verticalScrollBar().value())
                    self._band_dragging = False
                    self._band_press_idx = idx
                    self._sel_band.hide()
            elif t == QEvent.MouseMove:
                cur_pt = ev.position().toPoint()
                if getattr(self, "delegate", None) is not None:
                    h_idx = g.indexAt(cur_pt)
                    h_path = (self.model.items[h_idx.row()]["path"]
                              if h_idx.isValid() and 0 <= h_idx.row() < len(self.model.items) else None)
                    self.delegate.set_cursor_pos(ev.position(), h_path)
                if (getattr(self, "_sel_band", None) is not None
                        and self._band_start is not None):
                    if not (ev.buttons() & Qt.LeftButton):
                        # 鼠标拖出图片墙外释放后再移回，主动清理残留框选状态
                        self._band_start = None
                        self._band_content_start = None
                        self._band_dragging = False
                        self._band_press_idx = QModelIndex()
                        self._sel_band.hide()
                    else:
                        c_start = getattr(self, "_band_content_start", None)
                        if c_start is not None:
                            start_vp = c_start - QPoint(0, g.verticalScrollBar().value())
                        else:
                            start_vp = self._band_start
                        r = QRect(start_vp, cur_pt).normalized().intersected(g.viewport().rect())
                        if r.width() >= 10 or r.height() >= 10:
                            self._band_dragging = True
                            self._sel_band.setGeometry(r)
                            self._sel_band.show()
                            self._sel_band.raise_()
            elif t == QEvent.MouseButtonRelease and getattr(self, "_sel_band", None) is not None:
                was_band = bool(self._sel_band.isVisible() or getattr(self, "_band_dragging", False))
                self._band_dragging = False
                if was_band:
                    sel_rows = [ix.row() for ix in g.selectionModel().selectedIndexes()]
                    press_idx = getattr(self, "_band_press_idx", QModelIndex())
                    # 防止在单张卡片上微拖查看预览时被误勾选
                    allow_check = (
                        len(sel_rows) >= 2
                        or not press_idx.isValid()
                        or any(r != press_idx.row() for r in sel_rows)
                    )
                    if allow_check:
                        changed = False
                        for r in sel_rows:
                            if 0 <= r < len(self.model.items):
                                p = self.model.items[r]["path"]
                                if p not in self.model.checked:
                                    self.model.checked.add(p)
                                    changed = True
                        if changed:
                            self.checked = self.model.checked
                            self._selection_updated()
                self._band_start = None
                self._band_content_start = None
                self._band_press_idx = QModelIndex()
                self._sel_band.hide()
                sm_after = g.selectionModel()
                if sm_after is not None:
                    self._prev_sel_rows = len(sm_after.selectedRows())
            elif t in (QEvent.Leave, QEvent.FocusOut, QEvent.Hide, QEvent.WindowDeactivate):
                if t == QEvent.Leave and getattr(self, "delegate", None) is not None:
                    self.delegate.set_cursor_pos(None, None)
                if getattr(self, "_sel_band", None) is not None:
                    if t != QEvent.Leave or not (QApplication.mouseButtons() & Qt.LeftButton):
                        self._band_start = None
                        self._band_content_start = None
                        self._band_dragging = False
                        self._band_press_idx = QModelIndex()
                        self._sel_band.hide()
                    elif t == QEvent.Leave:
                        # 鼠标拖出视口且仍按住左键：监听一次全局释放确保松手必能清框
                        self._arm_band_release_guard()
        if g is not None and obj is g and ev.type() == QEvent.KeyPress:
            k = ev.key()
            if k == Qt.Key_Space:
                self._flush_pending_search()
                idx = g.currentIndex()
                if idx.isValid():
                    self.toggle_check(idx.row())
                    return True
            elif k in (Qt.Key_Return, Qt.Key_Enter):
                self._flush_pending_search()
                self.open_big()
                return True
            elif k == Qt.Key_A and ev.modifiers() == Qt.ControlModifier:
                self.select_all()
                return True
            elif k == Qt.Key_A and ev.modifiers() == Qt.NoModifier:
                self._flush_pending_search()
                if not (self._scan_running() or self._disposing or self._file_busy):
                    self.mark_current(True)
                return True
            elif k == Qt.Key_K and ev.modifiers() == Qt.NoModifier:
                self._flush_pending_search()
                if not (self._scan_running() or self._disposing or self._file_busy):
                    self.mark_current(False)
                return True
            elif k == Qt.Key_Delete:
                self._flush_pending_search()
                self.execute_disposal()
                return True
            return False
        return super().eventFilter(obj, ev)

    def _arm_band_release_guard(self):
        if getattr(self, "_band_release_guard", False):
            return
        qapp = QApplication.instance()
        if qapp is None:
            return
        self._band_release_guard = True
        qapp.installEventFilter(self)

    def _disarm_band_release_guard(self):
        if not getattr(self, "_band_release_guard", False):
            return
        self._band_release_guard = False
        qapp = QApplication.instance()
        if qapp is not None:
            try:
                qapp.removeEventFilter(self)
            except RuntimeError:
                pass

    def _flush_pending_search(self):
        if hasattr(self, "_search_timer") and self._search_timer.isActive():
            self.refresh()

    def _sync_grid_hover(self, *_args):
        g = getattr(self, "grid", None)
        d = getattr(self, "delegate", None)
        if g is None or d is None:
            return
        try:
            if not self.isVisible() or not g.isVisible():
                return
            vp = g.viewport()
            if vp.underMouse():
                local_pt = vp.mapFromGlobal(QCursor.pos())
                if vp.rect().contains(local_pt):
                    h_idx = g.indexAt(local_pt)
                    h_path = (self.model.items[h_idx.row()]["path"]
                              if h_idx.isValid() and 0 <= h_idx.row() < len(self.model.items) else None)
                    d.set_cursor_pos(QPointF(local_pt), h_path)
                    return
            if d._hovered_path is not None or d._cursor_pos is not None:
                d.set_cursor_pos(None, None)
        except RuntimeError:
            pass

    def toggle_check(self, row):
        if hasattr(self, "_search_timer") and self._search_timer.isActive():
            target_path = self.model.items[row]["path"] if 0 <= row < len(self.model.items) else None
            self.refresh()
            if target_path is None:
                return
            row = next((i for i, it in enumerate(self.model.items) if it["path"] == target_path), -1)
        if row < 0 or row >= len(self.model.items):
            return
        p = self.model.items[row]["path"]
        if p in self.model.checked:
            self.model.checked.discard(p)
            sm = self.grid.selectionModel()
            if sm is not None and len(sm.selectedRows()) >= 2:
                sm.select(self.model.index(row, 0), QItemSelectionModel.Deselect)
                self._prev_sel_rows = len(sm.selectedRows())
        else:
            self.model.checked.add(p)
        if getattr(self, "delegate", None) is not None:
            self.delegate.note_check(p)
        self.checked = self.model.checked
        self._selection_updated()

    def _selection_updated(self):
        if self._selected_only:
            self.refresh()
        else:
            self.grid.viewport().update()
            self._update_count_label()
            self._sync_lightbox()

    def _on_multi_select(self, selected=None, deselected=None):
        """多选（Ctrl/Shift/框选）≥2 张时自动勾选，Ctrl 取消多选中某张时同步取消勾选；框选拖拽途中等松手确认。"""
        if getattr(self, "_band_dragging", False):
            return
        sm = self.grid.selectionModel()
        rows = {ix.row() for ix in sm.selectedRows()} if sm is not None else set()
        prev_n = getattr(self, "_prev_sel_rows", 0)
        self._prev_sel_rows = len(rows)
        changed = False
        # 从多选态用 Ctrl+点击取消选中某项时同步移出勾选（普通单击切图仍保持仅浏览不误删勾选）
        if (prev_n >= 2 and deselected is not None and not deselected.isEmpty()
                and (QApplication.keyboardModifiers() & Qt.ControlModifier)):
            for ix in deselected.indexes():
                r = ix.row()
                if 0 <= r < len(self.model.items):
                    p = self.model.items[r]["path"]
                    if p in self.model.checked:
                        self.model.checked.discard(p)
                        changed = True
        if len(rows) >= 2:
            if prev_n >= 2 and selected is not None:
                target_rows = {ix.row() for ix in selected.indexes()}
            else:
                target_rows = rows
            for r in target_rows:
                if 0 <= r < len(self.model.items):
                    p = self.model.items[r]["path"]
                    if p not in self.model.checked:
                        self.model.checked.add(p)
                        changed = True
        if changed:
            self.checked = self.model.checked
            self._selection_updated()

    def _on_thumb_ready(self, _path):
        if not self._thumb_dirty:
            self._thumb_dirty = True
            self._thumb_timer.start()

    def _flush_thumb_update(self):
        self._thumb_dirty = False
        self.grid.viewport().update()
        self._sync_sweep_timer()

    def _sync_fade_visibility(self, *_a):
        """渐隐遮罩只在该方向还有可滚内容时显示（静止时显示会盖住卡片顶部）。"""
        sb = self.grid.verticalScrollBar()
        self._fade_top.setVisible(sb.value() > 0)
        self._fade_bottom.setVisible(sb.value() < sb.maximum())

    def _tick_sweep(self):
        """局部刷新仍在加载缩略图的可见卡片，避免全视口 20fps 重绘。"""
        if not hasattr(self, "grid") or not hasattr(self, "delegate"):
            return
        try:
            with self.thumbs._lock:
                pending_paths = set(self.thumbs._pending.keys())
        except Exception:
            pending_paths = set()
        if not pending_paths:
            self._sweep_timer.stop()
            return
        self.delegate._update_paths(pending_paths)

    def _sync_sweep_timer(self):
        """有 pending 缩略图才跑扫光动画。"""
        try:
            pending = len(self.thumbs._pending)
        except Exception:
            pending = 0
        if pending > 0 and not self._sweep_timer.isActive():
            self._sweep_timer.start()
        elif pending == 0 and self._sweep_timer.isActive():
            self._sweep_timer.stop()

    def _on_current_changed(self, cur, _prev):
        if cur.isValid() and cur.row() < len(self.model.items):
            self.show_preview(self.model.items[cur.row()]["path"])
        self._sync_actions()

    def _on_context_menu(self, pos):
        self._flush_pending_search()
        idx = self.grid.indexAt(pos)
        menu = GE.create_glass_menu(self, isDarkTheme(), menu_cls=QMenu)
        if idx.isValid() and 0 <= idx.row() < len(self.model.items):
            if idx != self.grid.currentIndex():
                sm = self.grid.selectionModel()
                if sm is not None:
                    sm.setCurrentIndex(idx, QItemSelectionModel.Current)
                else:
                    self.grid.setCurrentIndex(idx)
            target_path = self.model.items[idx.row()]["path"]
            def _row_of(path_str=target_path):
                return next((i for i, it in enumerate(self.model.items) if it["path"] == path_str), -1)

            def _toggle():
                r = _row_of()
                if r >= 0:
                    self.toggle_check(r)

            def _open_big():
                r = _row_of()
                if r >= 0:
                    self.grid.setCurrentIndex(self.model.index(r, 0))
                    self.open_big()

            def _mark(as_ad):
                if self._scan_running() or self._disposing or self._file_busy:
                    return
                r = _row_of()
                if r >= 0:
                    self.grid.setCurrentIndex(self.model.index(r, 0))
                    self.mark_current(as_ad)

            def _open_folder():
                r = _row_of()
                if r >= 0:
                    self.open_item_folder(r)

            busy_or_scan = self._scan_running() or self._disposing or self._file_busy
            menu.addAction("勾选 / 取消勾选", _toggle)
            menu.addAction("打开大图", _open_big)
            act_mark = menu.addAction("标记广告", lambda: _mark(True))
            act_keep = menu.addAction("本次保留", lambda: _mark(False))
            if busy_or_scan:
                act_mark.setEnabled(False)
                act_keep.setEnabled(False)
            menu.addAction("打开源文件文件夹", _open_folder)
            menu.addSeparator()
        menu.addAction("全选", self.select_all)
        menu.addAction("反选", self.invert_sel)
        menu.addAction("清除选择", self.clear_sel)
        menu.addAction("选相似组", self.select_similar_groups)
        menu.exec(self.grid.viewport().mapToGlobal(pos))

    def open_item_folder(self, row: int):
        """在资源管理器中定位该图片（右键菜单入口）。"""
        if not (0 <= row < len(self.model.items)):
            return self
        path = self.model.items[row]["path"]
        folder_path = Path(path).parent
        if not folder_path.exists():
            self._toast('源文件夹已不存在', ok=False)
            return self
        folder = str(folder_path)
        try:
            # explorer /select 高亮目标文件；使用紧邻逗号的无空格参数串以兼容含空格/逗号文件名
            if os.name == 'nt' and Path(path).exists():
                norm_p = os.path.normpath(str(Path(path)))
                if not any(ch in norm_p for ch in ('"', '\n', '\r')):
                    subprocess.Popen(f'explorer.exe /select,"{norm_p}"')
                    return self
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
        except Exception as e:
            self._info("提示", f"无法打开文件夹：{e}")
        return self

    def select_all(self):
        """全选 / 再按一次取消全选（toggle）。批量变更选区避免 O(N^2) 信号风暴。"""
        if hasattr(self, "_search_timer") and self._search_timer.isActive():
            self.refresh()
        items = list(self.model.items)
        if not items:
            return self
        visible_paths = {it['path'] for it in items}
        sm = self.grid.selectionModel() if hasattr(self, "grid") else None
        if visible_paths.issubset(self.model.checked):
            self.model.checked.difference_update(visible_paths)
            if sm is not None:
                sm.blockSignals(True)
                try:
                    sm.clearSelection()
                finally:
                    sm.blockSignals(False)
                self._prev_sel_rows = 0
            self._log("已取消全选")
        else:
            for it in items:
                self.model.checked.add(it["path"])
            self._log(f"已全选 {len(items)} 张")
        self.checked = self.model.checked
        self._selection_updated()
        return self

    def clear_sel(self):
        self._flush_pending_search()
        self.model.checked.clear()
        self.checked = self.model.checked
        self._prev_sel_rows = 0
        if hasattr(self, "grid"):
            sm = self.grid.selectionModel()
            if sm is not None:
                sm.blockSignals(True)
                try:
                    sm.clearSelection()
                finally:
                    sm.blockSignals(False)
        self._selection_updated()
        return self

    def invert_sel(self):
        """反选：已勾的取消、没勾的勾上（批量取消选区避免 O(N^2) 卡顿）。"""
        if hasattr(self, "_search_timer") and self._search_timer.isActive():
            self.refresh()
        sm = self.grid.selectionModel() if hasattr(self, "grid") else None
        deselect_sel = QItemSelection()
        for row, it in enumerate(list(self.model.items)):
            p = it["path"]
            if p in self.model.checked:
                self.model.checked.discard(p)
                if sm is not None:
                    ix = self.model.index(row, 0)
                    deselect_sel.select(ix, ix)
            else:
                self.model.checked.add(p)
        if sm is not None and not deselect_sel.isEmpty():
            sm.blockSignals(True)
            try:
                sm.select(deselect_sel, QItemSelectionModel.Deselect)
            finally:
                sm.blockSignals(False)
            self._prev_sel_rows = len(sm.selectedRows())
        self.checked = self.model.checked
        self._selection_updated()
        return self

    def _exit_selected_only_if_empty(self):
        if self._selected_only and not any(it["path"] in self.checked for it in self.items):
            self._selected_only = False
            if self._filters_before_selected is not None:
                self._set_filter_controls(*self._filters_before_selected)
                self._filters_before_selected = None

    def prune_deleted_paths(self, deleted_paths):
        """安全清理外部（如画质对比弹窗）已删除/隔离的图片条目，保持 checked 引用、缓存与相似组同步。"""
        if not deleted_paths:
            return
        rm_keys = {os.path.normcase(p) for p in deleted_paths}
        removed_exact = {it["path"] for it in self.items if os.path.normcase(it["path"]) in rm_keys}
        if not removed_exact:
            return
        bw = getattr(self, "_big_win", None)
        if bw is not None:
            try:
                if bw.path in removed_exact:
                    bw.close()
            except RuntimeError:
                self._big_win = None
        self.items = [it for it in self.items if it["path"] not in removed_exact]
        self._rebuild_item_index()
        self._pending_rows = [it for it in self._pending_rows if it["path"] not in removed_exact]
        for p in removed_exact:
            self.model.checked.discard(p)
            if hasattr(self, "_stat_cache"):
                self._stat_cache.pop(p, None)
            if hasattr(self, "_dim_cache"):
                self._dim_cache.pop(p, None)
        self.checked = self.model.checked
        if hasattr(self, "thumbs"):
            self.thumbs.invalidate(removed_exact)
        self._exit_selected_only_if_empty()
        self._apply_similar(self.similar_groups, update_status=False)

    def _prune_removed_roots(self, removed_roots):
        """清理被移除扫描根目录下的孤立结果、勾选项、相似组与目录进度。"""
        if not removed_roots:
            return
        removed_norm = [af._norm_root(r) for r in removed_roots]
        removed_keys = {os.path.normcase(r) for r in removed_norm}
        remain_roots = [af._norm_root(r) for r in self._roots]
        removed_paths = set()
        kept_items = []
        for it in self.items:
            p = it["path"]
            if (any(af._path_is_within(p, rr) for rr in removed_norm)
                    and not any(af._path_is_within(p, rr) for rr in remain_roots)):
                removed_paths.add(p)
            else:
                kept_items.append(it)
        if removed_paths:
            bw = getattr(self, "_big_win", None)
            if bw is not None:
                try:
                    if bw.path in removed_paths:
                        bw.close()
                except RuntimeError:
                    self._big_win = None
            self.items = kept_items
            self._rebuild_item_index()
            self._pending_rows = [it for it in self._pending_rows if it["path"] not in removed_paths]
            for p in removed_paths:
                self.model.checked.discard(p)
                if hasattr(self, "_stat_cache"):
                    self._stat_cache.pop(p, None)
                if hasattr(self, "_dim_cache"):
                    self._dim_cache.pop(p, None)
            self.checked = self.model.checked
            if hasattr(self, "thumbs"):
                self.thumbs.invalidate(removed_paths)
            self._exit_selected_only_if_empty()
            self._apply_similar(self.similar_groups, update_status=False)
        removed_total = 0
        removed_done = 0
        for key in list(self._folder_totals):
            if os.path.normcase(af._norm_root(key)) in removed_keys:
                removed_total += int(self._folder_totals.pop(key, 0) or 0)
                removed_done += int(self._folder_done.pop(key, 0) or 0)
        if removed_total:
            self.total_files = max(0, int(self.total_files) - removed_total)
        if removed_done:
            self._last_progress = max(0, int(getattr(self, "_last_progress", 0)) - removed_done)
        for it in self.items:
            it.pop("_folder", None)
            self._ensure_folder_label(it, remain_roots)
        if not self._roots:
            self._scan_outcome = None
            self._had_review_hits = False
            self.total_files = 0
            self._last_progress = 0
            self._cached_count = 0
        elif not self.items:
            self._had_review_hits = False

    def remove_folder(self, path=None):
        """移除一个导入文件夹（chip 右键 / 配置弹窗），同步清理该目录残留结果。"""
        if path is None:
            return self
        if self._scan_running() or self._disposing or self._file_busy:
            self._toast('当前任务完成后才能移除扫描文件夹', ok=False)
            return self
        target = af._norm_root(path)
        target_key = os.path.normcase(target)
        if not any(os.path.normcase(af._norm_root(r)) == target_key for r in self._roots):
            return self
        self._roots = [r for r in self._roots if os.path.normcase(af._norm_root(r)) != target_key]
        self._prune_removed_roots([target])
        self.folder_bar.rebuild()
        self.refresh()
        self._reload_reason_filter()
        self._toast(f"已移除文件夹：{Path(path).name or path}")
        return self

    def select_similar_groups(self):
        self._flush_pending_search()
        if not self.similar_groups:
            self.set_status("未发现相似组（或聚类尚未完成）")
            self._toast("当前未发现相似组", ok=False)
            return self
        if len(self._item_by_path) != len(self.items):
            self._rebuild_item_index()
        n = 0
        for g in self.similar_groups:
            for p in g:
                if p in self._item_by_path:
                    self.model.checked.add(p)
                    n += 1
        self.checked = self.model.checked
        self._selection_updated()
        self.set_status(f"已勾选 {n} 张相似图（{len(self.similar_groups)} 组）")
        return self

    # ---------- 弹窗 ----------
    def _dialog_parent(self):
        active = QApplication.activeModalWidget()
        if active is not None and active.isVisible():
            return active
        return self

    def _ask(self, title, content):
        dialog = NoticeDialog(self._dialog_parent(), title, content)
        try:
            return bool(dialog.exec())
        finally:
            dialog.deleteLater()

    def _info(self, title, content):
        dialog = NoticeDialog(self._dialog_parent(), title, content, confirmation=False)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _close_lightbox_if_open(self):
        bw = getattr(self, "_big_win", None)
        if bw is not None:
            self._big_win = None
            try:
                bw.close()
            except RuntimeError:
                pass

    def open_about(self):
        self._close_lightbox_if_open()
        dialog = AboutDialog(self, af.APP_VERSION)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _toast(self, content, ok=True):
        """CDS Toast：右下角 3000ms 自消失（claudecodeui 规范）。

        若当前存在可见模态弹窗（WorkbenchDialog），直接路由至该弹窗显示，避免被遮挡。
        """
        try:
            from cds_widgets import CDSToast
            host = self
            active = QApplication.activeModalWidget()
            if active is not None and isinstance(active, WorkbenchDialog) and active.isVisible():
                host = active
            CDSToast.show(host, content, "ok" if ok else "warn")
        except Exception:
            pass

    def open_palette(self):
        """⌘K 命令面板（claudecodeui 范式）：所有操作一个入口。"""
        if QApplication.activeModalWidget() is not None:
            return self
        self._close_lightbox_if_open()
        # 截屏前若主题淡出遮罩未结束，先移除它，避免模糊底图出现反色错乱
        prev_overlay = getattr(self, "_theme_overlay", None)
        if prev_overlay is not None:
            self._theme_overlay = None
            try:
                prev_overlay.hide()
                prev_overlay.deleteLater()
            except RuntimeError:
                pass
        self._flush_pending_search()
        palette = getattr(self, '_palette', None)
        if palette is not None:
            try:
                if palette.isVisible():
                    palette.close()
                    return self
                palette.deleteLater()
            except RuntimeError:
                pass
            self._palette = None
        scanning = self._scan_running()
        busy = self._disposing or self._file_busy
        idle = not scanning and not busy
        has_items = bool(self.model.items)
        has_checked = any(it["path"] in self.checked for it in self.items) if self.checked else False
        has_filtered = (self._selected_only or self.f_verdict.currentIndex() != 0
                        or self.f_reason.currentIndex() != 0 or bool(self.f_search.text()))
        cur_row = self.grid.currentIndex().row() if hasattr(self, "grid") else -1
        cur_path = self.model.items[cur_row]["path"] if 0 <= cur_row < len(self.model.items) else None
        def _open_cur_folder(target=cur_path):
            if not target:
                return
            row = next((i for i, it in enumerate(self.model.items) if it["path"] == target), -1)
            if row >= 0:
                self.open_item_folder(row)
        cmds = [
            ('添加文件夹', self.add_folder, idle, ''),
            ('扫描设置', self.open_config, idle, ''),
            ('打开隔离目录', self.open_quarantine_dir, True, ''),
            ("开始扫描", self.start_scan, idle and bool(self.get_roots()), ''),
            ("暂停 / 继续扫描", self.toggle_pause, scanning and not self.cancel.is_set(), ''),
            ("取消扫描", self.cancel_scan, scanning and not self.cancel.is_set(), ''),
            ("全选 / 取消全选", self.select_all, has_items, 'Ctrl+A'),
            ("反选", self.invert_sel, has_items, ''),
            ("清除选择", self.clear_sel, has_checked, ''),
            ("清除全部筛选", self.clear_filters, has_filtered, ''),
            ("返回筛选视图" if self._selected_only else "查看已选图片",
             lambda: self.set_selected_only(not self._selected_only),
             has_checked or self._selected_only, ''),
            ("打开当前图片所在文件夹", _open_cur_folder, bool(cur_path), ''),
            ("选相似组", self.select_similar_groups, bool(self.similar_groups), ''),
            ("执行处置", self.execute_disposal, idle and has_checked, 'Del'),
            ("撤销上次隔离处置", self.undo_disposal, idle and bool(self._undo_batch), 'Ctrl+Z'),
            ("规则管理…", self.open_rule_editor, idle, ''),
            ("广告扫描记录…", self.open_history, True, ''),
            ("文件夹画质对比…", self.open_folder_compare, idle, ''),
            ("隔离区管理…", self.restore_ui, idle, ''),
            ("导出 CSV 报告", self.export_report, has_items, ''),
            ("切换浅色 / 深色", self.toggle_theme, True, ''),
            (f"主题：{CDST.palette_label('atelier')}", lambda: self.set_palette("atelier"), True, ''),
            (f"主题：{CDST.palette_label('slate')}", lambda: self.set_palette("slate"), True, ''),
            (f"主题：{CDST.palette_label('sage')}", lambda: self.set_palette("sage"), True, ''),
            (f"主题：{CDST.palette_label('obsidian')}", lambda: self.set_palette("obsidian"), True, ''),
            ("卡片密度：紧凑", lambda: self.set_density("compact"), True, ''),
            ("卡片密度：标准", lambda: self.set_density("standard"), True, ''),
            ("卡片密度：大图", lambda: self.set_density("large"), True, ''),
            ("关于广告图过滤", self.open_about, True, ''),
        ]
        from cds_widgets import CDSCommandPalette
        self._palette = CDSCommandPalette.popup(self, cmds)
        return self

    def open_workbench_menu(self):
        menu = GE.create_glass_menu(self, isDarkTheme(), menu_cls=QMenu)
        for button in (self.btn_history, self.btn_compare, self.btn_restore, self.btn_palette, self.btn_theme, self.btn_about):
            action = menu.addAction(button.text())
            action.setEnabled(button.isEnabled())
            action.triggered.connect(lambda _=False, b=button: b.click())
        menu.exec(self.btn_more_actions.mapToGlobal(self.btn_more_actions.rect().bottomLeft()))

    def open_folder_compare(self, initial_dirs=None):
        """打开多文件夹图片画质与内容对比窗口。"""
        if self._disposing or self._file_busy or self._scan_running():
            self._toast('请在当前任务完成后使用文件夹画质对比', ok=False)
            return self
        self._close_lightbox_if_open()
        from compare_ui import FolderCompareDialog
        dirs = list(initial_dirs) if initial_dirs else None
        dlg = FolderCompareDialog(self, initial_dirs=dirs)
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()
        return self

    def build_config(self):
        return ConfigDialog(self, self.cfg)

    def open_config(self):
        if self._disposing or self._file_busy or self._scan_running():
            self._toast('请在当前任务完成后修改设置', ok=False)
            return
        self._close_lightbox_if_open()
        d = self.build_config()
        try:
            d.exec()
        finally:
            d.deleteLater()

    def build_rule_editor(self, parent=None, *, score_high_override=None):
        return RuleEditorLite(parent or self, self.cfg, score_high_override=score_high_override)

    def open_rule_editor(self):
        if self._disposing or self._file_busy or self._scan_running():
            self._toast('请在当前任务完成后修改规则', ok=False)
            return
        self._close_lightbox_if_open()
        d = self.build_rule_editor()
        try:
            d.exec()
        finally:
            d.deleteLater()

    # ---------- 拖入 ----------
    def dragEnterEvent(self, e):
        if (not (self._scan_running() or self._disposing or self._file_busy)
                and af.collect_dirs(e.mimeData())):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragMoveEvent(self, e):
        if (not (self._scan_running() or self._disposing or self._file_busy)
                and af.collect_dirs(e.mimeData())):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dropEvent(self, e):
        dirs = af.collect_dirs(e.mimeData())
        if dirs:
            self.add_folders(dirs)
            e.acceptProposedAction()
        else:
            e.ignore()

    def closeEvent(self, e):
        if (self._disposing or self._file_busy) and not self._ask(
                "正在处置", "文件操作正在进行中，退出会中断操作。确定退出？"):
            e.ignore()
            return
        self._closing = True
        self.cancel.set()
        if hasattr(self, "_sim_cancel"):
            self._sim_cancel.set()
        self._preview_loader.stop()
        self.pause.clear()
        try:
            self._timer.stop()
        except Exception:
            pass
        try:
            self.thumbs.stop()
        except Exception:
            pass
        for name in ('_preview_timer', '_resize_timer', '_thumb_timer', '_sweep_timer', '_search_timer'):
            timer = getattr(self, name, None)
            if timer is not None:
                timer.stop()
        for owner, t_attr in (
            (self.grid.itemDelegate() if hasattr(self, 'grid') else None, '_birth_timer'),
            (self.grid.itemDelegate() if hasattr(self, 'grid') else None, '_fx_timer'),
            (getattr(self, 'dot', None), '_timer'),
            (getattr(getattr(self, 'folder_bar', None), 'wave', None), '_timer'),
        ):
            timer = getattr(owner, t_attr, None) if owner is not None else None
            if timer is not None:
                try:
                    timer.stop()
                except RuntimeError:
                    pass
        if self._big_win is not None:
            try:
                self._big_win.close()
            except RuntimeError:
                pass
        palette = getattr(self, "_palette", None)
        if palette is not None:
            try:
                palette.close()
            except RuntimeError:
                pass
            self._palette = None
        try:
            from cds_widgets import CDSToast
            CDSToast.close_for_host(self)
        except Exception:
            pass
        tracker = getattr(self, "_glass_tracker", None)
        if tracker is not None:
            try:
                tracker.uninstall()
            except RuntimeError:
                pass
            self._glass_tracker = None
        self._disarm_band_release_guard()
        GE.deregister_qfluent_tree(self)
        # 短超时收敛轻量后台线程（含隔离区文件操作线程），并在无活跃扫描/处置写入时安全关闭 SQLite 缓存防文件句柄泄漏
        for t_attr in ("_sim_thread", "scan_thread", "_dispose_thread", "_quarantine_thread"):
            th = getattr(self, t_attr, None)
            if th is not None and th.is_alive():
                try:
                    th.join(timeout=1.5 if t_attr in ("_dispose_thread", "_quarantine_thread") else 0.6)
                except Exception:
                    pass
        if getattr(self, "_cache", None) is not None:
            still_using_cache = any(
                getattr(self, attr, None) is not None and getattr(self, attr).is_alive()
                for attr in ("scan_thread", "_sim_thread")
            )
            if not still_using_cache:
                try:
                    self._cache.commit()
                    self._cache.close()
                except Exception:
                    pass
        e.accept()

    # ---------- 文件夹 ----------
    def add_folder(self):
        d = QFileDialog.getExistingDirectory(self, "选择要扫描的文件夹")
        if d:
            self.add_folders([d])

    def add_folders(self, dirs):
        if self._scan_running() or self._disposing or self._file_busy:
            self._toast('当前任务完成后才能添加扫描文件夹', ok=False)
            return self
        before = len(self._roots)
        seen = {os.path.normcase(af._norm_root(r)) for r in self._roots}
        for d in dirs:
            norm = af._norm_root(os.path.abspath(str(d)))
            key = os.path.normcase(norm)
            if key not in seen:
                seen.add(key)
                self._roots.append(norm)
        added = len(self._roots) - before
        if added:
            if not self.items:
                self._scan_outcome = None
            self._toast(f"已添加 {added} 个文件夹（共 {len(self._roots)} 个）")
        elif dirs:
            self._toast("所选文件夹已在扫描列表中")
        if hasattr(self, "folder_bar"):
            self.folder_bar.rebuild()
            self.refresh()
        return self

    def get_roots(self):
        return list(self._roots)

    def toggle_log(self, on):
        self.log.setVisible(bool(on))
        self.log.setFixedHeight(130 if on else 0)
        self.btn_log.setText("收起日志" if on else "操作日志")
        try:
            from cds_widgets import CDSToast
            CDSToast._layout_stack(self)
        except Exception:
            pass

    def _log(self, msg, *, update_status=True, role=None):
        """状态栏 + 操作日志面板双写。"""
        if not msg:
            return
        if update_status:
            self.set_status(msg, role=role)
        if hasattr(self, "log"):
            from datetime import datetime
            self.log.append(f"[{datetime.now():%H:%M:%S}] {msg}")

    # ---------- 扫描 ----------
    def _scan_running(self):
        # 工作线程结束后，仍需处理完本轮队列，再允许新扫描或文件处置。
        return self._scan_active or bool(self.scan_thread and self.scan_thread.is_alive())

    def start_scan(self):
        if self._disposing or self._file_busy:
            self._info('提示', '请等待当前文件操作完成')
            return
        roots = self.get_roots()
        if not roots:
            self._info("提示", "请先点击左上角「添加文件夹」或将文件夹拖入窗口")
            return
        if self._scan_running():
            self._info("提示", "扫描正在进行中")
            return
        enable = {"filename": self.cfg.get("_enable_filename", True),
                  "shape": self.cfg.get("_enable_shape", True),
                  "qr": self.cfg.get("qr", {}).get("enabled", af.DEFAULT_CONFIG["qr"]["enabled"]),
                  "ocr": self.cfg.get("ocr", {}).get("enabled", af.DEFAULT_CONFIG["ocr"]["enabled"])}
        if not any(enable.values()):
            self._info("提示", "至少启用一种识别方式")
            return
        if self._cache is None:
            try:
                self._cache = af.Cache(af.CACHE_PATH)
            except Exception as exc:
                self._info('缓存初始化失败', str(exc))
                return
        self.cfg["disposal"] = self._current_disposal()
        self.cfg["_last_enable"] = dict(enable)
        try:
            self._cache.check_config_version(self.cfg, enable)
        except Exception:
            pass
        self._save_config_safe()
        self._scan_generation += 1
        self._sim_generation += 1
        if hasattr(self, "_sim_cancel"):
            self._sim_cancel.set()
        self._sim_cancel = threading.Event()
        scan_gen = self._scan_generation
        self._last_scan_id = None
        self._undo_batch = None
        self._undo_dsts = None
        self._undo_scan_id = None
        self._scan_enable = dict(enable)
        self._scan_roots_snapshot = [af._norm_root(r) for r in roots]
        with self._clean_counts_lock:
            self._folder_clean_counts = {}
        _scan_kinds = {'total', 'cached', 'current', 'folders', 'folder_progress',
                       'item', 'progress', 'cancelled', 'done', 'scan_error'}
        kept_events = []
        while True:
            try:
                ev_item = self.scan_q.get_nowait()
            except queue.Empty:
                break
            if isinstance(ev_item, tuple) and len(ev_item) >= 1 and ev_item[0] in _scan_kinds:
                continue
            kept_events.append(ev_item)
        for ev_item in kept_events:
            self.scan_q.put(ev_item)
        self._cached_count = 0
        self.cancel.clear()
        self.pause.clear()
        self.btn_pause.setEnabled(True)
        self.btn_pause.setText("暂停")
        if self._big_win is not None:
            try:
                self._big_win.close()
            except RuntimeError:
                pass
            self._big_win = None
        self._sweep_timer.stop()
        self.thumbs.clear()
        self.items.clear()
        self._item_by_path.clear()
        self._selected_only = False
        self._filters_before_selected = None
        self._scan_outcome = None
        self._had_review_hits = False
        self._reason_keys = set()
        self._set_filter_controls(self.f_verdict.currentIndex(), search=self.f_search.text())
        self._update_reason_choices(set())
        self._review_totals = {v: 0 for v in ('ad', 'suspect', 'error')}
        self.checked.clear()
        self.model.checked.clear()
        self._prev_sel_rows = 0
        self.grid.clearSelection()
        self.model.reset_items([])
        self.similar_groups = []
        self._sim_map = {}
        self.model.sim_map = {}
        self.model.sim_groups = []
        self._folder_totals = {}
        self._folder_done = {}
        self._pending_rows.clear()
        self._current_file = None
        self._current_root = None
        self.total_files = 0
        self._stat_cache = {}
        self._dim_cache = {}
        self._scan_t0 = time.monotonic()
        self.btn_scan.setEnabled(False)
        self.dot.set_state("running")
        self._log(f"开始扫描：{len(roots)} 个文件夹")
        self.set_status("正在收集文件…")
        self._last_progress = 0
        self.progress.setValue(0)
        self.folder_bar.update_progress()
        scan_out_q = _GenQueue(
            self.scan_q, scan_gen, lambda: self._scan_generation,
            roots_norm=self._scan_roots_snapshot,
            clean_counts=self._folder_clean_counts,
            clean_lock=self._clean_counts_lock,
        )
        self.scan_thread = threading.Thread(
            target=af.scan_worker,
            args=(roots, copy.deepcopy(self.cfg), enable, self._cache, scan_out_q, self.cancel, self.pause),
            daemon=True)
        self._scan_active = True
        self.scan_thread.start()
        self.refresh()
        self._sync_actions()
        return self

    def toggle_pause(self):
        """暂停/继续扫描（引擎分批提交，暂停时真正停下不再烧 CPU）。"""
        if not self.scan_thread or not self.scan_thread.is_alive() or self.cancel.is_set():
            return self
        if self.pause.is_set():
            self.pause.clear()
            self.btn_pause.setText("暂停")
            self.set_status("继续扫描…")
            self._log("继续扫描", update_status=False)
        else:
            self.pause.set()
            self.btn_pause.setText("继续")
            self.set_status(f"已暂停 · {getattr(self, '_last_progress', 0)}/{self.total_files} · 命中 {len(self.items)}")
            self._log(f"暂停扫描（{getattr(self, '_last_progress', 0)}/{self.total_files}）", update_status=False)
        if hasattr(self, "folder_bar"):
            self.folder_bar.update_progress()
        return self

    def cancel_scan(self):
        if not self._scan_running():
            return self
        self.cancel.set()
        self.pause.clear()
        self.set_status("取消中…", role="warn")
        if hasattr(self, "folder_bar"):
            self.folder_bar.update_progress()
        self._sync_actions()
        return self

    # ---------- 轮询 ----------
    def _poll_queue(self):
        if not self._scan_active and self.scan_thread is not None and not self.scan_thread.is_alive():
            self.scan_thread = None
            self._sync_actions()
            self.refresh()
        items_batch = []
        latest_progress = None
        done = cancelled = False
        disposed = restored = None
        similar = None
        qop = None
        cached_n = None
        scan_error = None
        folder_updated = False
        current_hit = False
        deadline = time.perf_counter() + .012
        norm_roots = None
        try:
            for _ in range(5000):
                if time.perf_counter() >= deadline:
                    break
                kind, payload = self.scan_q.get_nowait()
                if kind == "total":
                    self.total_files = payload
                    self.progress.setValue(0)
                elif kind == "cached":
                    cached_n = payload
                    self._cached_count = payload
                elif kind == "current":
                    root, fname = payload
                    self._current_root = root
                    self._current_file = (str(Path(root) / fname) if root else fname)
                    current_hit = True
                elif kind == "folders":
                    self._folder_totals = {af._norm_root(k): int(v) for k, v in (payload or {}).items()}
                    folder_updated = True
                elif kind == "folder_progress":
                    r, d, t = payload
                    rk = af._norm_root(r)
                    self._folder_done[rk] = d
                    self._folder_totals[rk] = t
                    folder_updated = True
                elif kind == "item":
                    if payload["verdict"] in ("ad", "suspect", "error"):
                        if norm_roots is None:
                            norm_roots = [af._norm_root(r) for r in self.get_roots()]
                        self._ensure_folder_label(payload, norm_roots)
                        st_pair = payload.get("_stat")
                        if st_pair is not None:
                            if not hasattr(self, "_stat_cache"):
                                self._stat_cache = {}
                            self._stat_cache[payload["path"]] = st_pair
                        self._had_review_hits = True
                        self.items.append(payload)
                        self._item_by_path[payload["path"]] = payload
                        self._review_totals[payload['verdict']] += 1
                        items_batch.append(payload)
                elif kind == "progress":
                    latest_progress = payload
                elif kind == "cancelled":
                    cancelled = True
                elif kind == "disposed":
                    disposed = payload
                elif kind == "restored":
                    restored = payload
                elif kind == "similar":
                    generation, groups = payload
                    if generation == self._sim_generation:
                        similar = groups
                elif kind == "quarantine_op":
                    qop = payload
                elif kind == "done":
                    done = True
                elif kind == 'scan_error':
                    scan_error = payload
        except queue.Empty:
            pass
        except Exception:
            import traceback
            traceback.print_exc()

        try:
            pending_dialogs: list[tuple[str, str]] = []
            flushed = False
            if items_batch:
                self._pending_rows.extend(items_batch)
                keys = {self._reason_key_of(reason) for item in items_batch for reason in item['reasons']}
                keys.discard('')
                if not keys <= self._reason_keys:
                    self._reason_keys.update(keys)
                    if self._update_reason_choices(self._reason_keys):
                        self._pending_rows.clear()
                        self.refresh()
                        flushed = True
            flushed = self._flush_rows() or flushed
            if items_batch and not flushed:
                self._update_count_label()
            if latest_progress is not None:
                self._last_progress = latest_progress
                self.progress.setValue(int(latest_progress * 100 / max(1, self.total_files)))
                cached_hint = f" · 缓存 {self._cached_count}" if self._cached_count else ""
                if self.cancel.is_set():
                    self.set_status("取消中…", role="warn")
                elif self.pause.is_set():
                    self.set_status(f"已暂停 · {latest_progress}/{self.total_files} · 命中 {len(self.items)}", role="warn")
                else:
                    self.set_status(f"{latest_progress}/{self.total_files}{cached_hint} · 命中 {len(self.items)}", role="clay")
            if folder_updated or latest_progress is not None or current_hit:
                self.folder_bar.update_progress()
            if scan_error is not None:
                self._scan_active = False
                self._scan_outcome = 'failed'
                self.btn_scan.setEnabled(True)
                self.btn_pause.setEnabled(False)
                self.btn_pause.setText("暂停")
                self.dot.set_state('ready')
                self.pause.clear()
                t = self.scan_thread
                if t is not None:
                    if t.is_alive():
                        t.join(timeout=0.5)
                    if not t.is_alive():
                        self.scan_thread = None
                self._current_file = self._current_root = None
                self.folder_bar.update_progress()
                self.set_status('扫描失败，请查看提示后重试', role='danger')
                self._log(f'扫描失败：{scan_error}', update_status=False)
                self._pending_rows.clear()
                self.refresh()
                pending_dialogs.append(('扫描失败', scan_error))
            elif cancelled:
                self._scan_active = False
                self._scan_outcome = 'cancelled'
                self.btn_scan.setEnabled(True)
                self.btn_pause.setEnabled(False)
                self.btn_pause.setText("暂停")
                self.dot.set_state("ready")
                self.pause.clear()
                t = self.scan_thread
                if t is not None:
                    if t.is_alive():
                        t.join(timeout=0.5)
                    if not t.is_alive():
                        self.scan_thread = None
                self._current_file = self._current_root = None
                self.folder_bar.update_progress()
                cancel_msg = (f"已取消 · {self._last_progress}/{self.total_files} · 命中 {len(self.items)}"
                              if (self._last_progress or self.items) else "已取消")
                self.set_status(cancel_msg)
                self._pending_rows.clear()
                self.refresh()
                self._reload_reason_filter()
            elif done:
                self._scan_active = False
                self._scan_outcome = 'complete'
                self.btn_scan.setEnabled(True)
                self.btn_pause.setEnabled(False)
                self.btn_pause.setText("暂停")
                self.dot.set_state("ready")
                self.pause.clear()
                t = self.scan_thread
                if t is not None:
                    if t.is_alive():
                        t.join(timeout=0.5)
                    if not t.is_alive():
                        self.scan_thread = None
                n_ad = sum(1 for it in self.items if it["verdict"] == "ad")
                n_su = sum(it['verdict'] == 'suspect' for it in self.items)
                n_er = sum(it['verdict'] == 'error' for it in self.items)
                self._log(f"扫描完成：{self.total_files} 张 · 广告 {n_ad} / 疑似 {n_su} / 异常 {n_er}")
                roots_now = list(self._scan_roots_snapshot) if getattr(self, "_scan_roots_snapshot", None) else self.get_roots()
                root_names = self._root_display_names(roots_now)
                norm_roots_now = [af._norm_root(r) for r in roots_now]
                with self._clean_counts_lock:
                    clean_snapshot = dict(self._folder_clean_counts)
                clean_ci: dict[str, int] = {}
                for ck, cv in clean_snapshot.items():
                    key_ci = os.path.normcase(af._norm_root(ck)) if ck else ""
                    clean_ci[key_ci] = clean_ci.get(key_ci, 0) + int(cv)
                totals_ci: dict[str, int] = {}
                for tk, tv in self._folder_totals.items():
                    key_ci = os.path.normcase(af._norm_root(tk)) if tk else ""
                    totals_ci[key_ci] = max(totals_ci.get(key_ci, 0), int(tv))
                per_folder_map = {}
                for nr in norm_roots_now:
                    nr_ci = os.path.normcase(nr)
                    per_folder_map[nr_ci] = {
                        "path": nr,
                        "name": root_names.get(nr, Path(nr).name or nr),
                        "total": int(totals_ci.get(nr_ci, 0)),
                        "hits": 0, "ad": 0, "suspect": 0, "error": 0,
                        "clean": int(clean_ci.get(nr_ci, 0)),
                    }
                for it in self.items:
                    r_belong = af._root_of(it["path"], norm_roots_now) if norm_roots_now else ""
                    slot = per_folder_map.get(os.path.normcase(r_belong))
                    if slot is not None:
                        slot["hits"] += 1
                        v = it.get("verdict")
                        if v in ("ad", "suspect", "error"):
                            slot[v] += 1
                folder_stats_list = []
                for nr in norm_roots_now:
                    slot = per_folder_map.get(os.path.normcase(nr))
                    if slot is not None:
                        if slot["total"] == 0:
                            slot["total"] = slot["hits"] + slot["clean"]
                        folder_stats_list.append(slot)
                hit_samples = []
                for it in self.items[:100]:
                    rs = it.get("reasons") or []
                    first_reason = rs[0].get("label", "") if rs and isinstance(rs[0], dict) else ""
                    hit_samples.append({
                        "path": it.get("path", ""),
                        "verdict": it.get("verdict", ""),
                        "score": round(float(it.get("score", 0) or 0), 1),
                        "reason": str(first_reason)[:100],
                    })
                import uuid
                rec_id = f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
                self._last_scan_id = rec_id
                af.append_history({
                    "id": rec_id,
                    "status": "complete",
                    "time": time.strftime("%F %T"),
                    "roots": [root_names.get(af._norm_root(r), Path(r).name or r) for r in roots_now],
                    "root_paths": norm_roots_now,
                    "folder_stats": folder_stats_list,
                    "total": self.total_files,
                    "cached": int(getattr(self, "_cached_count", 0) or 0),
                    "hits": len(self.items), "ad": n_ad, "suspect": n_su, "error": n_er,
                    "enable": dict(getattr(self, "_scan_enable", {})),
                    "disposed": {"quarantine": 0, "recycle": 0, "delete": 0},
                    "hit_samples": hit_samples,
                    "duration": round(time.monotonic() - getattr(self, "_scan_t0", time.monotonic()), 1)})
                self._current_file = None
                self._current_root = None
                self.folder_bar.update_progress()
                self._pending_rows.clear()
                self.refresh()
                self._reload_reason_filter()
                self.folder_bar.update_progress()
                self._start_similar()
            if disposed is not None:
                mode, moved, errors, ok_paths = disposed[0], disposed[1], disposed[2], disposed[3]
                q_root_str = disposed[4] if len(disposed) > 4 else None
                ok_dsts = disposed[5] if len(disposed) > 5 else None
                self._disposing = False
                self._scan_generation += 1
                if moved > 0 and getattr(self, "_last_scan_id", None):
                    af.update_history_disposal(self._last_scan_id, mode, moved)
                if mode == "quarantine" and ok_paths and q_root_str:
                    self._undo_batch = (q_root_str, list(ok_paths))
                    self._undo_dsts = list(ok_dsts) if ok_dsts else None
                    self._undo_scan_id = getattr(self, "_last_scan_id", None)
                elif mode in ("recycle", "delete") and moved > 0:
                    # 执行非隔离处置后清理旧隔离撤销批次，避免后续 Ctrl+Z 意外还原旧批次目录文件
                    self._undo_batch = None
                    self._undo_dsts = None
                    self._undo_scan_id = None
                if mode == "quarantine" and moved > 0 and q_root_str and self._quarantine_override is None:
                    q_norm = af._norm_root(q_root_str)
                    known = list(self.cfg.get('quarantine_locations', []))
                    known_keys = {os.path.normcase(af._norm_root(p)) for p in known if p}
                    if os.path.normcase(q_norm) not in known_keys:
                        known.append(q_norm)
                        self.cfg['quarantine_locations'] = known
                        try:
                            af.save_config(self.cfg)
                        except Exception:
                            pass
                pset = set(ok_paths)
                self.thumbs.invalidate(pset)
                self.items = [it for it in self.items if it["path"] not in pset]
                self._rebuild_item_index()
                for p in pset:
                    self.model.checked.discard(p)
                    if hasattr(self, "_stat_cache"):
                        self._stat_cache.pop(p, None)
                    if hasattr(self, "_dim_cache"):
                        self._dim_cache.pop(p, None)
                self.checked = self.model.checked
                self._exit_selected_only_if_empty()
                # 先过滤相似组再刷新，避免详情区与卡片相似徽标出现一帧陈旧残留
                live_after_dispose = {it['path'] for it in self.items}
                self.similar_groups = [
                    grp for grp in ([p for p in g if p in live_after_dispose] for g in self.similar_groups)
                    if len(grp) >= 2
                ]
                self._sim_map = {p: i for i, g in enumerate(self.similar_groups) for p in g}
                self.model.sim_map = self._sim_map
                self.model.sim_groups = self.similar_groups
                self.refresh()
                self._reload_reason_filter()
                self._apply_similar(self.similar_groups, update_status=False)
                msg = f"处置完成：{moved} 张成功" + (f"，{len(errors)} 张失败" if errors else "")
                status_role = 'ok' if not errors else ('danger' if moved == 0 else 'warn')
                mode_label = {"quarantine": "隔离", "recycle": "回收站", "delete": "删除"}.get(mode, mode)
                self._log("处置（" + mode_label + "）" + msg, update_status=False)
                for err in errors[:50]:
                    self._log(f"  失败：{err}", update_status=False)
                self.set_status(msg, role=status_role)
                self._toast(msg, ok=not errors)
                if errors:
                    more = f"\n…另有 {len(errors) - 5} 项失败（详见操作日志）" if len(errors) > 5 else ""
                    pending_dialogs.append(("处置结果", msg + "\n" + "\n".join(errors[:5]) + more))
            if restored is not None:
                restored_n, errors = restored[0], restored[1]
                retry_batch = restored[2] if len(restored) > 2 else None
                retry_dsts = restored[3] if len(restored) > 3 else None
                restored_paths = restored[4] if len(restored) > 4 else None
                restored_scan_id = restored[5] if len(restored) > 5 else None
                self._disposing = False
                if restored_n > 0 and restored_scan_id:
                    af.update_history_disposal(restored_scan_id, "quarantine", -restored_n)
                if restored_paths:
                    self.thumbs.invalidate(restored_paths)
                    for rp in restored_paths:
                        if hasattr(self, "_stat_cache"):
                            self._stat_cache.pop(rp, None)
                        if hasattr(self, "_dim_cache"):
                            self._dim_cache.pop(rp, None)
                elif restored_n > 0:
                    self.thumbs.clear()
                if retry_batch:
                    self._undo_batch = retry_batch
                    self._undo_dsts = retry_dsts
                    self._undo_scan_id = restored_scan_id
                msg = f"恢复完成：{restored_n} 张" + (f"，{len(errors)} 张失败" if errors else "")
                status_role = 'ok' if not errors else ('danger' if restored_n == 0 else 'warn')
                self._log(f"从隔离区恢复 {restored_n} 张" + (f"（{len(errors)} 张失败）" if errors else ""),
                          update_status=False)
                for err in errors[:50]:
                    self._log(f"  失败：{err}", update_status=False)
                self.set_status(msg, role=status_role)
                self._toast(msg, ok=not errors)
                if errors:
                    more = f"\n…另有 {len(errors) - 5} 项失败（详见操作日志）" if len(errors) > 5 else ""
                    pending_dialogs.append(("恢复结果", "\n".join(errors[:5]) + more))
            if similar is not None:
                self._apply_similar(similar)
            if qop is not None:
                self._file_busy = False
                verb, n, errors = qop[:3]
                affected_paths = qop[3] if len(qop) > 3 else None
                if verb == "还原" and n > 0:
                    hist_id = getattr(self, "_undo_scan_id", None) or getattr(self, "_last_scan_id", None)
                    if hist_id:
                        try:
                            af.update_history_disposal(hist_id, "quarantine", -n)
                        except Exception:
                            pass
                    if affected_paths:
                        self.thumbs.invalidate(affected_paths)
                        for ap in affected_paths:
                            if hasattr(self, "_stat_cache"):
                                self._stat_cache.pop(ap, None)
                            if hasattr(self, "_dim_cache"):
                                self._dim_cache.pop(ap, None)
                    else:
                        self.thumbs.clear()
                if n > 0 and self._undo_batch is not None:
                    self._refresh_undo_batch()
                msg = f"隔离区{verb}：{n} 项" + (f"，{len(errors)} 项失败" if errors else "")
                status_role = 'ok' if not errors else ('danger' if n == 0 else 'warn')
                self._log(msg, update_status=False)
                for err in errors[:50]:
                    self._log(f"  失败：{err}", update_status=False)
                self.set_status(msg, role=status_role)
                self._toast(msg, ok=not errors)
                if errors:
                    more = f"\n…另有 {len(errors) - 5} 项失败（详见操作日志）" if len(errors) > 5 else ""
                    pending_dialogs.append((f"隔离区{verb}结果", "\n".join(errors[:5]) + more))
                dlg = getattr(self, "_qdlg", None)
                if dlg is not None:
                    try:
                        dlg.reload()
                    except RuntimeError:
                        self._qdlg = None
            self._sync_actions()
            if (not getattr(self, "_closing", False)
                    and (not self.scan_q.empty() or bool(self._pending_rows))
                    and not self._poll_burst_scheduled):
                self._poll_burst_scheduled = True
                QTimer.singleShot(16, self._poll_queue_burst)
            if pending_dialogs and not getattr(self, "_closing", False):
                self._show_deferred_dialogs(pending_dialogs)
        except Exception:
            import traceback
            traceback.print_exc()

    def _show_deferred_dialogs(self, dialogs):
        if getattr(self, "_closing", False) or not dialogs:
            return
        if getattr(self, "_showing_deferred_dialogs", False):
            self._deferred_dialog_queue = getattr(self, "_deferred_dialog_queue", []) + list(dialogs)
            return
        self._showing_deferred_dialogs = True
        queue_items = list(dialogs)
        try:
            while queue_items:
                title, body = queue_items.pop(0)
                if getattr(self, "_closing", False):
                    return
                try:
                    self._info(title, body)
                except RuntimeError:
                    return
                extra = getattr(self, "_deferred_dialog_queue", None)
                if extra:
                    queue_items.extend(extra)
                    extra.clear()
        finally:
            self._showing_deferred_dialogs = False

    def _poll_queue_burst(self):
        self._poll_burst_scheduled = False
        if getattr(self, "_closing", False):
            return
        self._poll_queue()

    @staticmethod
    def _root_display_names(roots) -> dict[str, str]:
        """为每个扫描根目录生成展示名；遇到同名文件夹时自动附加父级或盘符消歧。"""
        norms = [af._norm_root(r) for r in roots]
        base_counts: dict[str, int] = {}
        bases: dict[str, str] = {}
        for nr in norms:
            b = Path(nr).name or af._root_label(Path(nr))
            bases[nr] = b
            key = os.path.normcase(b)
            base_counts[key] = base_counts.get(key, 0) + 1
        out: dict[str, str] = {}
        for nr in norms:
            b = bases[nr]
            if base_counts[os.path.normcase(b)] <= 1 or not Path(nr).name:
                out[nr] = b
            else:
                p = Path(nr)
                parent_lbl = p.parent.name or af._root_label(p.parent)
                out[nr] = f"{parent_lbl}/{b}" if parent_lbl else b
        return out

    def _ensure_folder_label(self, it, norm_roots=None, root_names=None):
        """确保条目带有来源文件夹展示标签（兼容大小写、盘符根目录与同名目录消歧）。"""
        if it.get("_folder"):
            return
        p_str = it.get("path", "")
        if not p_str:
            return
        if norm_roots is None:
            norm_roots = [af._norm_root(r) for r in self.get_roots()]
        if root_names is None:
            root_names = self._root_display_names(norm_roots)
        best = ""
        for r in norm_roots:
            if af._path_is_within(p_str, r) and len(r) > len(best):
                best = r
        if best:
            root_label = root_names.get(best) or Path(best).name or af._root_label(Path(best))
            rel = p_str[len(best):].lstrip("\\/")
            parent = str(Path(rel).parent).replace("\\", "/") if rel else ""
            if parent and parent != ".":
                it["_folder"] = f"{root_label}/{parent}"
            else:
                it["_folder"] = root_label
        else:
            parent_path = Path(p_str).parent
            it["_folder"] = parent_path.name or af._root_label(parent_path)

    def _flush_rows(self, limit=120):
        if not self._pending_rows:
            return False
        if hasattr(self, "_search_timer") and self._search_timer.isActive():
            return False
        sort_idx = self.f_sort.currentIndex() if hasattr(self, "f_sort") else 0
        if sort_idx != 0 and self._scan_running():
            now_m = time.monotonic()
            if len(self._pending_rows) < 240 and now_m - getattr(self, "_last_sort_flush_ts", 0.0) < 0.35:
                return False
            self._last_sort_flush_ts = now_m
            limit = max(limit, len(self._pending_rows))
        batch = self._pending_rows[:limit]
        del self._pending_rows[:limit]
        fp = self._filter_params()
        add = [it for it in batch if self._passes_filter(it, fp)]
        if add:
            norm_roots = [af._norm_root(r) for r in self.get_roots()]
            root_names = self._root_display_names(norm_roots)
            for it in add:
                self._ensure_folder_label(it, norm_roots, root_names)
            if sort_idx != 0:
                cur = self._current_item()
                cur_path = cur["path"] if cur else None
                sm_prev = self.grid.selectionModel()
                sel_paths = {
                    self.model.items[ix.row()]["path"]
                    for ix in (sm_prev.selectedRows() if sm_prev is not None else ())
                    if 0 <= ix.row() < len(self.model.items)
                }
                scroll_val = self.grid.verticalScrollBar().value()
                self.model.reset_items(self._sorted_items(self.model.items + add))
                sm = self.grid.selectionModel()
                if sm is not None:
                    if sel_paths:
                        sel = QItemSelection()
                        for r_i, it_i in enumerate(self.model.items):
                            if it_i["path"] in sel_paths:
                                ix_i = self.model.index(r_i, 0)
                                sel.select(ix_i, ix_i)
                        if not sel.isEmpty():
                            sm.blockSignals(True)
                            try:
                                sm.select(sel, QItemSelectionModel.ClearAndSelect)
                            finally:
                                sm.blockSignals(False)
                    self._prev_sel_rows = len(sm.selectedRows())
                else:
                    self._prev_sel_rows = 0
                if cur_path:
                    new_row = next((i for i, it in enumerate(self.model.items) if it["path"] == cur_path), -1)
                    if new_row >= 0 and sm is not None:
                        sm.setCurrentIndex(self.model.index(new_row, 0), QItemSelectionModel.NoUpdate)
                def _restore_scroll(v=scroll_val):
                    if getattr(self, "_closing", False):
                        return
                    try:
                        self.grid.verticalScrollBar().setValue(v)
                    except RuntimeError:
                        pass
                QTimer.singleShot(0, _restore_scroll)
            else:
                start = len(self.model.items)
                self.model.beginInsertRows(QModelIndex(), start, start + len(add) - 1)
                self.model.items.extend(add)
                self.model.endInsertRows()
            if not self.grid.currentIndex().isValid() and self.model.items:
                self.grid.setCurrentIndex(self.model.index(0, 0))
            self.grid.itemDelegate().note_birth([x["path"] for x in add])
            self._sync_fade_visibility()
            self._update_count_label()
            if getattr(self, "_preview_path", None) and self._current_item() is not None:
                row = self.grid.currentIndex().row()
                self.preview_index.setText(f'{row + 1} / {len(self.model.items)}' if row >= 0 else f'— / {len(self.model.items)}')
            self._sync_actions()
            return True
        return False

    # ---------- 筛选 ----------
    def _set_filter_controls(self, verdict=0, reason='全部原因', search=''):
        self._search_timer.stop()
        for control in (self.f_verdict, self.f_reason, self.f_search):
            control.blockSignals(True)
        try:
            self.f_verdict.setCurrentIndex(verdict)
            self.f_reason.setCurrentIndex(max(0, self.f_reason.findText(reason)))
            self.f_search.setText(search)
            self.f_search.clearButton.setVisible(bool(search) and self.f_search.hasFocus())
        finally:
            for control in (self.f_verdict, self.f_reason, self.f_search):
                control.blockSignals(False)

    def clear_filters(self):
        """只清除筛选，不清除任何勾选或改变排序。"""
        self._selected_only = False
        self._filters_before_selected = None
        self._set_filter_controls()
        self.refresh()

    def set_selected_only(self, enabled):
        enabled = bool(enabled)
        if enabled == self._selected_only:
            return
        if enabled:
            self._filters_before_selected = (self.f_verdict.currentIndex(), self.f_reason.currentText(),
                                             self.f_search.text())
            self._set_filter_controls()
        elif self._filters_before_selected is not None:
            self._set_filter_controls(*self._filters_before_selected)
            self._filters_before_selected = None
        self._selected_only = enabled
        self.refresh()

    def _filter_params(self):
        return (self.f_verdict.currentText(), self.f_reason.currentText(),
                self.f_search.text().strip())

    def _passes_filter(self, it, fp=None):
        if self._selected_only and it['path'] not in self.checked:
            return False
        if fp is None:
            fp = self._filter_params()
        v, r, q = fp
        if v == "广告" and it["verdict"] != "ad":
            return False
        if v == "疑似" and it["verdict"] != "suspect":
            return False
        if v == "异常" and it['verdict'] != 'error':
            return False
        if r != "全部原因" and not any(self._reason_key_of(h) == r for h in it["reasons"]):
            return False
        if q and q.casefold() not in it["path"].casefold():
            return False
        return True

    def _stat(self, path: str):
        """懒加载 size/mtime 缓存（排序用）；文件被处置后返回 None。"""
        if not hasattr(self, "_stat_cache"):
            self._stat_cache = {}
        if path not in self._stat_cache:
            try:
                st = os.stat(path)
                self._stat_cache[path] = (st.st_size, st.st_mtime)
            except OSError:
                self._stat_cache[path] = None
        return self._stat_cache[path]

    def _sorted_items(self, items):
        idx = self.f_sort.currentIndex() if hasattr(self, "f_sort") else 0
        if idx == 0:
            return items
        if idx == 1:
            return sorted(items, key=lambda it: Path(it["path"]).name.lower())
        if idx == 2:
            return sorted(items, key=lambda it: (self._stat(it["path"]) or (0, 0))[0], reverse=True)
        if idx == 3:
            return sorted(items, key=lambda it: (self._stat(it["path"]) or (0, 0))[1], reverse=True)
        return sorted(items, key=lambda it: it.get("score", 0), reverse=True)

    def _rebuild_item_index(self):
        self._item_by_path = {it["path"]: it for it in self.items}

    def _get_item(self, path: str):
        if len(self._item_by_path) != len(self.items):
            self._rebuild_item_index()
        it = self._item_by_path.get(path)
        if it is None and any(x["path"] == path for x in self.items):
            self._rebuild_item_index()
            it = self._item_by_path.get(path)
        return it

    def refresh(self):
        if hasattr(self, "_search_timer"):
            self._search_timer.stop()
        self._pending_rows.clear()
        self._rebuild_item_index()
        self._review_totals = {v: 0 for v in ('ad', 'suspect', 'error')}
        norm_roots = [af._norm_root(r) for r in self.get_roots()] if self.items else None
        root_names = self._root_display_names(norm_roots) if norm_roots else None
        for item in self.items:
            if item['verdict'] in self._review_totals:
                self._review_totals[item['verdict']] += 1
            self._ensure_folder_label(item, norm_roots, root_names)
        current = self._current_item()
        previous_row = max(0, self.grid.currentIndex().row())
        current_path = current['path'] if current else None
        self.model.reset_items(self._sorted_items([it for it in self.items if self._passes_filter(it)]))
        self._prev_sel_rows = 0
        self._sync_fade_visibility()
        self.model.checked = self.checked
        self.grid.viewport().update()
        self._update_count_label()
        if self.model.items:
            row = next((i for i, it in enumerate(self.model.items) if it['path'] == current_path),
                       min(previous_row, len(self.model.items) - 1))
            self.grid.setCurrentIndex(self.model.index(row, 0))
        else:
            self._preview_timer.stop()
            self._resize_timer.stop()
            if hasattr(self, "_preview_loader"):
                self._preview_loader.cancel()
            self._pending_preview = self._preview_path = None
            self._pix = None
            self.preview.clear()
            self.preview.setText('当前没有待审图片')
            self._last_info_key = None
            self.info.clear()
            self.detail_filename.setText('尚未选择图片')
            self.detail_path.clear()
            self.preview_index.setText('— / —')
            self.detail_badge.setText('未选中')
            self.detail_badge.setFixedHeight(26)
            self.detail_badge.setAlignment(Qt.AlignCenter)
            self.detail_badge.setStyleSheet(f"#detailBadge {{ {CDST.glass_pill_qss(isDarkTheme(), 'gray', radius=12)} }}")
        # 空状态：仅在「无结果且没在扫描」时出现
        e = getattr(self, "_empty", None)
        if e is not None:
            scanning = self._scan_running()
            e.setVisible(len(self.model.items) == 0 and not scanning)
            if self.items:
                e.title.setText('当前没有已选图片' if self._selected_only and not self.checked else '没有符合筛选条件的图片')
                e.desc.setText('调整判定、命中原因或路径搜索。\n隐藏的已选图片仍保留在待处置集合中。')
            elif self._scan_outcome == 'complete':
                e.title.setText('本次审查已完成' if self._had_review_hits else '本次扫描没有待审图片')
                e.desc.setText(f'本次扫描 {self.total_files} 张图片。可重新扫描或添加其他文件夹。')
            elif self._scan_outcome == 'cancelled':
                e.title.setText('扫描已取消')
                e.desc.setText(f'已处理 {self._last_progress}/{self.total_files} 张，已产生的待审结果和勾选予以保留。')
            elif self._scan_outcome == 'failed':
                e.title.setText('扫描未完成')
                e.desc.setText('检查扫描目录和错误提示后重试；已产生的结果仍可审查。')
            elif self.get_roots():
                e.title.setText(f'已添加 {len(self.get_roots())} 个文件夹')
                e.desc.setText('点击“开始扫描”，广告、疑似和异常图片会显示在这里。')
            else:
                e.title.setText('开始一次图片审查')
                e.desc.setText('添加本地文件夹，或把文件夹拖入窗口。\n所有识别均在本机完成。')
            self._sync_grid_overlays()
            if hasattr(e, "sync_layout"):
                e.sync_layout()
        self._sync_actions()
        self._sync_lightbox()
        self._sync_grid_hover()

    def _reload_reason_filter(self):
        self._reason_keys = {self._reason_key_of(reason) for item in self.items for reason in item['reasons']}
        self._reason_keys.discard('')
        if self._update_reason_choices(self._reason_keys):
            self.refresh()

    @staticmethod
    def _reason_key(label):
        return (label.split(']')[0] + ']') if label.startswith('OCR[') and ']' in label else label.split(' ')[0]

    @classmethod
    def _reason_key_of(cls, reason: dict) -> str:
        label = str(reason.get('label', '')).strip()
        if not label:
            return ''
        rtype = reason.get('type', '')
        if rtype in ('filename', 'whitelist'):
            return label
        if rtype == 'ocr' and label.startswith('OCR[') and ']' in label:
            return label.split(']', 1)[0] + ']'
        return cls._reason_key(label)

    def _update_reason_choices(self, labels):
        items = ['全部原因'] + sorted(labels)
        cur = self.f_reason.currentText()
        self.f_reason.blockSignals(True)
        self.f_reason.clear()
        self.f_reason.addItems(items)
        self.f_reason.setCurrentIndex(items.index(cur) if cur in items else 0)
        self.f_reason.blockSignals(False)
        return self.f_reason.currentText() != cur

    def _update_count_label(self):
        """全局勾选与当前筛选分别计数，处置始终作用于全局勾选。"""
        n_hit = len(self.model.items)
        d = isDarkTheme()
        pal_key = CDST.get_palette()
        self.pill_hit.setText(f"待审 {len(self.items)}")
        self.pill_hit.setFixedHeight(22)
        self.pill_hit.setAlignment(Qt.AlignCenter)
        hit_style_key = (d, pal_key)
        if getattr(self, "_pill_hit_style_key", None) != hit_style_key:
            self._pill_hit_style_key = hit_style_key
            self.pill_hit.setStyleSheet(
                f"#countPill {{ {CDST.glass_pill_qss(d, 'gray', radius=10, pad='1px 9px')} }}")
        if len(self._item_by_path) != len(self.items):
            self._rebuild_item_index()
        if not self.checked:
            picked = []
        elif len(self.checked) <= len(self._item_by_path):
            picked = [self._item_by_path[p] for p in self.checked if p in self._item_by_path]
        else:
            picked = [it for it in self.items if it['path'] in self.checked]
        n_sel = len(picked) if self.items else len(self.checked)
        size = sum((self._stat(it['path']) or (0, 0))[0] for it in picked) / 1048576
        visible = sum(it['path'] in self.checked for it in self.model.items) if self.checked else 0
        self.pill_sel.setText(f"已选 {n_sel} 张 · {size:.1f} MB")
        self.pill_sel.setFixedHeight(22)
        self.pill_sel.setAlignment(Qt.AlignCenter)
        role = "clay" if n_sel else "gray"
        sel_style_key = (d, pal_key, role)
        if getattr(self, "_pill_sel_style_key", None) != sel_style_key:
            self._pill_sel_style_key = sel_style_key
            self.pill_sel.setStyleSheet(
                f"#countPill {{ {CDST.glass_pill_qss(d, role, radius=10, pad='1px 10px')} }}")
        self.pill_sel.setVisible(True)
        self.lbl_count.setToolTip(f"全部待审 {len(self.items)} · 当前显示 {n_hit} · 全局已选 {n_sel} · 可见已选 {visible}")
        if hasattr(self, 'selection_scope'):
            hidden = max(0, n_sel - visible)
            self.selection_scope.setText(f'当前筛选内已选 {visible} 张' + (f'，隐藏 {hidden} 张' if hidden else ''))
            totals = self._review_totals
            self.verdict_tabs.update_counts((len(self.items), totals['ad'], totals['suspect'], totals['error']))
            self.results_scope.setText(f'显示 {n_hit} / 待审 {len(self.items)}')
            self.results_scope.setToolTip('显示为当前筛选内图片数；待审包括广告、疑似、异常，不含正常图片')
            scope_style_key = (d, pal_key, bool(hidden))
            if getattr(self, "_scope_style_key", None) != scope_style_key:
                self._scope_style_key = scope_style_key
                self.selection_scope.setStyleSheet('color:' + CDST.sem(d, 'warn' if hidden else 'gray')[0])
            self.btn_selected.setVisible(bool(n_sel) or self._selected_only)
            self.btn_selected.setChecked(self._selected_only)
            self.btn_selected.setText('返回筛选' if self._selected_only else '查看已选')
            self.btn_selected.setToolTip('查看全部勾选图片，再次点击返回原筛选；勾选不会被清除')
            filtered = self._selected_only or self.f_verdict.currentIndex() != 0 or self.f_reason.currentIndex() != 0 or bool(self.f_search.text())
            self.btn_reset_filters.setEnabled(filtered)
            self.btn_all.setText('取消全选' if n_hit and visible == n_hit else '全选')
            self.btn_all.setEnabled(bool(n_hit))
            self.btn_all.setToolTip('仅切换当前筛选内的图片，保留筛选外勾选；Ctrl+A')
            self.btn_invert.setEnabled(bool(n_hit))
            self.btn_clear.setEnabled(bool(n_sel))
            self.btn_clear.setToolTip('清除全部勾选，包括被筛选隐藏的图片')
            if self.similar_groups:
                n_sim_p = sum(len(g) for g in self.similar_groups)
                self.btn_similar.setToolTip(
                    f'勾选全部 {len(self.similar_groups)} 组共 {n_sim_p} 张相似图（含筛选外成员）')
            else:
                self.btn_similar.setToolTip('勾选全部相似组，包含当前筛选外的组成员')
            self.btn_export.setEnabled(bool(n_hit))
            mode = self._current_disposal()
            verb = {'quarantine': '隔离', 'recycle': '移入回收站', 'delete': '永久删除'}[mode]
            self.btn_dispose.setText(f'{verb} {n_sel} 张')
            is_del = (mode == 'delete')
            fg = CDST.c(d, CDSTT.danger_solid if is_del else CDSTT.clay)
            fg_hover = CDST.c(d, CDSTT.danger_solid_hover if is_del else CDST.CLAY_HOVER)
            fg_text = '#ffffff' if is_del else CDST.c(d, CDSTT.text_on_clay)
            dis_bg = "rgba(255,255,255,0.05)" if d else "rgba(28,24,20,0.05)"
            dis_fg = "rgba(255,255,255,0.32)" if d else "rgba(28,24,20,0.34)"
            css = (f'PrimaryPushButton {{'
                   f' background:{fg};'
                   f' color:{fg_text}; border:1px solid {fg};'
                   f' border-radius:{CDST.R_LG}px; padding:5px 14px; font-weight:600; outline:none; }}'
                   f'PrimaryPushButton:hover {{ background:{fg_hover}; border-color:{fg_hover}; }}'
                   f'PrimaryPushButton:pressed {{ background:{fg}; border-color:{fg}; }}'
                   f'PrimaryPushButton:disabled {{ background:{dis_bg};'
                   f' color:{dis_fg}; border-color:{CDST.c(d, CDSTT.border)}; }}')
            if getattr(self, '_dispose_css', None) != css:
                setCustomStyleSheet(self.btn_dispose, css, css)
                GE.set_primary_button_icon_colors(self.btn_dispose, fg_text, dis_fg)
                self._dispose_css = css
            self._sync_actions(has_checked=bool(picked))

    def _sync_actions(self, *, has_checked=None):
        if not hasattr(self, 'btn_dispose'):
            return
        scanning = self._scan_running()
        busy = self._disposing or self._file_busy
        if has_checked is None:
            if not self.checked:
                has_checked = False
            elif len(self._item_by_path) == len(self.items) and len(self.checked) <= len(self._item_by_path):
                has_checked = any(p in self._item_by_path for p in self.checked)
            else:
                has_checked = any(it['path'] in self.checked for it in self.items)
        self.btn_scan.setEnabled(not scanning and not busy)
        thread_alive = bool(self.scan_thread and self.scan_thread.is_alive())
        self.btn_pause.setEnabled(thread_alive and not self.cancel.is_set())
        self.btn_cancel.setEnabled(scanning and not self.cancel.is_set())
        self.btn_pause.setVisible(scanning)
        self.btn_cancel.setVisible(scanning)
        self.btn_dispose.setEnabled(has_checked and not scanning and not busy)
        self.btn_restore.setEnabled(not scanning and not busy)
        self.btn_undo.setEnabled(bool(self._undo_batch) and not scanning and not busy)
        self.seg_disposal.setEnabled(not busy)
        for name in ('btn_cfg', 'btn_rules', 'btn_add', 'btn_compare'):
            btn = getattr(self, name, None)
            if btn is not None:
                btn.setEnabled(not scanning and not busy)
        # 扫描/处置中不禁用整个滚动区，保留悬停看路径与右键打开目录，仅禁用芯片移除按钮
        self.folder_bar._scroll.setEnabled(True)
        for chip in self.folder_bar._chips.values():
            if hasattr(chip, 'btn_x'):
                chip.btn_x.setEnabled(not scanning and not busy)
        current = self._current_item()
        cur_row = self.grid.currentIndex().row() if hasattr(self, 'grid') else -1
        n_vis = len(self.model.items)
        has_cur = current is not None
        for name in ('btn_mark', 'btn_keep'):
            getattr(self, name).setEnabled(has_cur and not scanning and not busy)
        self.btn_big.setEnabled(has_cur and not busy)
        self.btn_prev.setEnabled(has_cur and cur_row > 0 and not busy)
        self.btn_next.setEnabled(has_cur and 0 <= cur_row < n_vis - 1 and not busy)
        bw = getattr(self, "_big_win", None)
        if bw is not None:
            try:
                if bw.isVisible():
                    bw._sync_mark_btn()
            except RuntimeError:
                self._big_win = None
        hdlg = getattr(self, "_hdlg", None)
        if hdlg is not None:
            try:
                if hdlg.isVisible() and hasattr(hdlg, "_sync_ledger_buttons"):
                    hdlg._sync_ledger_buttons()
            except RuntimeError:
                self._hdlg = None

    def _quarantine_root(self):
        if self._quarantine_override is not None:
            return Path(self._quarantine_override)
        custom = str(self.cfg.get('quarantine_dir', '') or '').strip()
        if custom:
            return Path(custom).expanduser().resolve()
        roots = self.get_roots()
        base = Path(roots[0]).anchor if roots else Path.home().anchor
        return Path(base) / af.QUARANTINE_NAME

    def _paint_detail_badge(self, it):
        """详情头判定徽标：语义色（红=广告 / 琥珀=疑似 / 蓝=异常 / 绿=干净）。
        与计数药丸统一 26px 高。"""
        v = it.get("verdict", "clean")
        role = CDST.ROLE_BY_VERDICT.get(v, "gray")
        d = isDarkTheme()
        pal = CDST.get_palette()
        self.detail_badge.setText(
            f"{VERDICT_TEXT.get(v, v)} {it.get('score', 0):.0f}")
        self.detail_badge.setFixedHeight(26)
        self.detail_badge.setAlignment(Qt.AlignCenter)
        key = (d, pal, role)
        if getattr(self, "_detail_badge_key", None) != key:
            self._detail_badge_key = key
            self.detail_badge.setStyleSheet(
                f"#detailBadge {{ {CDST.glass_pill_qss(d, role, radius=12)} font-weight: 600; }}")

    # ---------- 相似 ----------
    def _start_similar(self):
        if not self.cfg.get("phash", {}).get("enabled", True) or len(self.items) < 2:
            return
        paths = [it["path"] for it in self.items]
        thr = int(self.cfg.get("phash", {}).get("threshold", 6))
        self._sim_generation += 1
        generation = self._sim_generation
        if hasattr(self, "_sim_cancel"):
            self._sim_cancel.set()
        cancel_ev = threading.Event()
        self._sim_cancel = cancel_ev
        known_stats = {k: v for k, v in getattr(self, "_stat_cache", {}).items() if v is not None}

        def work():
            try:
                groups = af.cluster_similar(paths, thr, self._cache, stats=known_stats, cancel=cancel_ev)
            except Exception:
                return
            if not cancel_ev.is_set():
                self.scan_q.put(("similar", (generation, groups)))

        th = threading.Thread(target=work, daemon=True)
        self._sim_thread = th
        th.start()

    def _apply_similar(self, groups, *, update_status=True):
        live = {it['path'] for it in self.items}
        groups = [[path for path in group if path in live] for group in groups]
        groups = [group for group in groups if len(group) >= 2]
        self.similar_groups = groups
        self._sim_map = {p: i for i, g in enumerate(groups) for p in g}
        self.model.sim_map = self._sim_map
        self.model.sim_groups = groups
        if hasattr(self, "btn_similar"):
            if groups:
                n_sim_p = sum(len(g) for g in groups)
                self.btn_similar.setToolTip(
                    f'勾选全部 {len(groups)} 组共 {n_sim_p} 张相似图（含筛选外成员）')
            else:
                self.btn_similar.setToolTip('勾选全部相似组，包含当前筛选外的组成员')
        self.grid.viewport().update()
        if groups and update_status:
            n_p = sum(len(g) for g in groups)
            cur_st = self.status.text() if hasattr(self, "status") else ""
            # 仅在当前仍展示“扫描完成”状态时追加相似组摘要，不丢失原有扫描统计，也不覆盖后续用户处置/错误提示
            if cur_st.startswith("扫描完成"):
                base_st = cur_st.split(" · 相似 ")[0]
                self.set_status(f"{base_st} · 相似 {len(groups)} 组共 {n_p} 张", role="ok")
            elif not cur_st or cur_st == "就绪":
                self.set_status(f"命中 {len(self.items)} 张 · 相似 {len(groups)} 组共 {n_p} 张", role="ok")
            self._log(f"相似聚类完成：{len(groups)} 组共 {n_p} 张", update_status=False)
        cur_p = getattr(self, "_preview_path", None)
        if cur_p:
            it = self._get_item(cur_p)
            if it is not None:
                self._refresh_detail_text(it)

    # ---------- 预览 ----------
    def _current_item(self):
        idx = self.grid.currentIndex()
        if idx.isValid() and idx.row() < len(self.model.items):
            return self.model.items[idx.row()]
        return None

    def _show_preview_placeholder(self, path: str):
        dpr = max(1.0, min(3.0, float(self.devicePixelRatioF())))
        tw = max(200, self.preview.width() - 6)
        th = max(120, self.preview.height() - 6)
        cached_thumb = self.thumbs.peek(path) if hasattr(self, "thumbs") else None
        if cached_thumb is not None and not cached_thumb.isNull():
            scaled = cached_thumb.scaled(
                max(1, int(round(tw * dpr))), max(1, int(round(th * dpr))),
                Qt.KeepAspectRatio, Qt.SmoothTransformation)
            if dpr > 1.0:
                scaled.setDevicePixelRatio(dpr)
            scaled = _round_pixmap(scaled, 8.0)
            self._pix = scaled
            self.preview.setPixmap(scaled)
        else:
            self._pix = None
            self.preview.clear()
            self.preview.setText('正在加载预览…')

    def show_preview(self, path):
        self._pending_preview = path
        it = self._get_item(path)
        if it is not None:
            self._refresh_detail_text(it)
        if path != self._preview_path:
            self._preview_path = path
            if hasattr(self, "_preview_loader"):
                self._preview_loader.cancel()
            self._show_preview_placeholder(path)
            self._preview_timer.start()
        elif self._pix is None:
            self._preview_timer.start()

    def _refresh_detail_text(self, it):
        path = it["path"]
        self.detail_filename.setText(Path(path).name)
        self.detail_filename.setToolTip(path)
        fm = QFontMetrics(self.detail_path.font())
        self.detail_path.setText(fm.elidedText(path, Qt.ElideMiddle, max(140, self.detail.width() - 40)))
        self.detail_path.setToolTip(path)
        cur_row = self.grid.currentIndex().row()
        if 0 <= cur_row < len(self.model.items) and self.model.items[cur_row]["path"] == path:
            row = cur_row
        else:
            row = next((i for i, item in enumerate(self.model.items) if item["path"] == path), cur_row)
        self.preview_index.setText(f'{row + 1} / {len(self.model.items)}' if row >= 0 else f'— / {len(self.model.items)}')
        meta_parts = []
        st = self._stat(path)
        if st is not None:
            meta_parts.append(_format_file_size(st[0]))
        dims = getattr(self, "_dim_cache", {}).get(path)
        if dims and dims[0] > 0 and dims[1] > 0:
            meta_parts.append(f"{dims[0]} × {dims[1]}")
        info = f"文件信息 · {' · '.join(meta_parts)}\n" if meta_parts else ""
        info += f"判定证据 · {VERDICT_TEXT.get(it['verdict'], it['verdict'])} · 规则得分 {it['score']:.0f}\n"
        reason_lines = []
        for h in it["reasons"]:
            lbl = h.get("label", "")
            det = h.get("detail", "")
            if h.get("type") == "qr" and det and det not in lbl:
                reason_lines.append(f"· {lbl}（内容：{det}）")
            else:
                reason_lines.append(f"· {lbl}")
        info += "\n".join(reason_lines)
        if it.get("ocr_text"):
            info += f"\n\nOCR 识别文本\n{it['ocr_text']}"
        else:
            info += '\n\nOCR 识别文本\n未获取文字（可能未启用或由其他规则提前判定）。'
        gi = self._sim_map.get(path)
        if gi is not None:
            info += f"\n相似组: {len(self.similar_groups[gi])} 张"
        # 文本与主题均未变化时不重写 QTextEdit，避免重置滚动条位置与用户文字选区
        dark = isDarkTheme()
        info_key = (info, dark, CDST.get_palette())
        if getattr(self, "_last_info_key", None) != info_key:
            self._last_info_key = info_key
            txt_col = CDST.c(dark, CDSTT.text)
            txt2_col = CDST.c(dark, CDSTT.text_2)
            txt3_col = CDST.c(dark, CDSTT.text_3)
            v_role = CDST.ROLE_BY_VERDICT.get(it["verdict"], "info")
            v_fg = CDST.c(dark, getattr(CDSTT, v_role, CDSTT.info))
            ocr_bg = "rgba(255,255,255,0.05)" if dark else "rgba(28,24,20,0.045)"
            blocks = []
            if meta_parts:
                blocks.append(
                    f"<div style='margin-bottom:6px;line-height:1.45;'>"
                    f"<span style='color:{txt3_col};font-size:11px;font-weight:600;'>文件信息 · </span>"
                    f"<span style='color:{txt_col};font-size:12px;'>{_html.escape(' · '.join(meta_parts))}</span></div>"
                )
            blocks.append(
                f"<div style='margin-bottom:2px;color:{txt3_col};font-size:11px;font-weight:600;'>"
                f"判定证据 · <span style='color:{v_fg};'>{_html.escape(VERDICT_TEXT.get(it['verdict'], it['verdict']))}</span>"
                f" · 规则得分 {it['score']:.0f}</div>"
            )
            if reason_lines:
                r_html = "<br/>".join(f"<span style='color:{txt_col};'>{_html.escape(line)}</span>" for line in reason_lines)
                blocks.append(f"<div style='margin:2px 0 8px 2px;font-size:12px;line-height:1.5;'>{r_html}</div>")
            blocks.append(f"<div style='margin-top:6px;color:{txt3_col};font-size:11px;font-weight:600;'>OCR 识别文本</div>")
            if it.get("ocr_text"):
                blocks.append(
                    f"<div style='margin-top:3px;padding:6px 8px;background:{ocr_bg};"
                    f"color:{txt2_col};font-size:12px;line-height:1.45;'>"
                    f"{_html.escape(it['ocr_text']).replace(chr(10), '<br/>')}</div>"
                )
            else:
                blocks.append(
                    f"<div style='margin-top:2px;color:{txt3_col};font-size:12px;'>"
                    f"未获取文字（可能未启用或由其他规则提前判定）。</div>"
                )
            if gi is not None:
                warn_fg = CDST.c(dark, CDSTT.warn)
                blocks.append(
                    f"<div style='margin-top:6px;color:{warn_fg};font-size:11px;font-weight:600;'>"
                    f"相似组: {len(self.similar_groups[gi])} 张</div>"
                )
            self.info.setHtml(
                f"<div style='font-family:\"Microsoft YaHei UI\";font-size:12px;'>{''.join(blocks)}</div>"
            )
        self._paint_detail_badge(it)

    def _on_detail_path_menu(self, pos):
        cur = self._current_item()
        if not cur:
            return
        full_path = cur["path"]
        menu = GE.create_glass_menu(self, isDarkTheme(), menu_cls=QMenu)
        def _copy_full():
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(full_path)
            self._toast("已复制完整文件路径")
        menu.addAction("复制完整路径", _copy_full)
        menu.addAction("复制文件名", lambda: (QApplication.clipboard().setText(Path(full_path).name) if QApplication.clipboard() else None, self._toast("已复制文件名")))
        menu.addSeparator()
        def _reveal_detail_path(p_str=full_path):
            r = next((i for i, it in enumerate(self.model.items) if it["path"] == p_str), -1)
            if r >= 0:
                self.open_item_folder(r)
            else:
                fp = Path(p_str)
                if fp.exists() and os.name == "nt":
                    norm_p = os.path.normpath(str(fp))
                    if not any(ch in norm_p for ch in ('"', '\n', '\r')):
                        subprocess.Popen(f'explorer.exe /select,"{norm_p}"')
                        return
                if fp.parent.exists():
                    QDesktopServices.openUrl(QUrl.fromLocalFile(str(fp.parent)))
                else:
                    self._toast("源文件夹已不存在", ok=False)
        menu.addAction("在资源管理器中定位", _reveal_detail_path)
        menu.exec(self.detail_path.mapToGlobal(pos))

    def _flush_preview(self):
        self._preview_timer.stop()
        path = self._pending_preview
        if not path:
            return
        if path != self._preview_path:
            self._preview_path = path
            self._show_preview_placeholder(path)
        it = self._get_item(path)
        if not it:
            return
        self._refresh_detail_text(it)

        dpr = max(1.0, min(3.0, float(self.devicePixelRatioF())))
        tw = max(200, self.preview.width() - 6)
        th = max(120, self.preview.height() - 6)
        self._preview_loader.request(path, int(round(max(tw, th, 720) * dpr)))

    def _preview_loaded(self, result):
        generation, path, data, w, h, original, _, error = result
        if generation != self._preview_loader.generation or path != self._preview_path:
            return
        if isinstance(original, (tuple, list)) and len(original) == 2 and original[0] > 0 and original[1] > 0:
            if not hasattr(self, "_dim_cache"):
                self._dim_cache = {}
            self._dim_cache[path] = (int(original[0]), int(original[1]))
        if data is None:
            self._on_preview_err((path, error))
            return
        it = self._get_item(path)
        if it is not None:
            self._refresh_detail_text(it)
        dpr = max(1.0, min(3.0, float(self.devicePixelRatioF())))
        tw = max(1, int(round(max(200, self.preview.width() - 6) * dpr)))
        th = max(1, int(round(max(120, self.preview.height() - 6) * dpr)))
        image = data if isinstance(data, QImage) else QImage(data, w, h, w * 3, QImage.Format_RGB888).copy()
        self._pix = QPixmap.fromImage(image).scaled(
            tw, th, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        if dpr > 1.0:
            self._pix.setDevicePixelRatio(dpr)
        self._pix = _round_pixmap(self._pix, 8.0)
        self.preview.setPixmap(self._pix)

    def _on_preview_err(self, msg):
        path, err = msg
        if self._preview_path == path:
            self._pix = None
            self.preview.setText(f"预览失败 {err}")

    def showEvent(self, e):
        super().showEvent(e)
        GE.apply_window_glass(self, self.theme == 'dark', backdrop=True)
        self._sync_titlebar()   # 首次显示时窗口尺寸才最终确定

    def _grid_column_count(self) -> int:
        n = len(self.model.items)
        if n >= 2:
            y0 = self.grid.visualRect(self.model.index(0, 0)).y()
            cols = 1
            for r in range(1, min(n, 32)):
                if self.grid.visualRect(self.model.index(r, 0)).y() == y0:
                    cols += 1
                else:
                    return max(1, cols)
        gs = self.grid.gridSize()
        return max(1, self.grid.viewport().width() // max(1, gs.width()))

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_K and (e.modifiers() & Qt.ControlModifier):
            if QApplication.activeModalWidget() is None:
                self.open_palette()
            return
        palette = getattr(self, "_palette", None)
        palette_open = False
        if palette is not None:
            try:
                palette_open = palette.isVisible()
            except RuntimeError:
                self._palette = None
        if QApplication.activeModalWidget() is None and not palette_open:
            from PySide6.QtWidgets import QComboBox, QLineEdit, QPlainTextEdit, QSpinBox, QTextEdit
            fw = QApplication.focusWidget()
            is_input = isinstance(fw, (QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox,
                                         QComboBox, ComboBox, SearchLineEdit, TextEdit))
            if not is_input:
                k, mod = e.key(), e.modifiers()
                if k == Qt.Key_A and mod == Qt.ControlModifier:
                    self.select_all()
                    return
                if k == Qt.Key_A and mod == Qt.NoModifier:
                    self._flush_pending_search()
                    if not (self._scan_running() or self._disposing or self._file_busy):
                        self.mark_current(True)
                    return
                if k == Qt.Key_K and mod == Qt.NoModifier:
                    self._flush_pending_search()
                    if not (self._scan_running() or self._disposing or self._file_busy):
                        self.mark_current(False)
                    return
                if k == Qt.Key_Delete and mod == Qt.NoModifier:
                    self._flush_pending_search()
                    self.execute_disposal()
                    return
                if k == Qt.Key_Space and mod == Qt.NoModifier:
                    self._flush_pending_search()
                    idx = self.grid.currentIndex()
                    if idx.isValid():
                        self.toggle_check(idx.row())
                    return
                if k in (Qt.Key_Return, Qt.Key_Enter) and mod == Qt.NoModifier:
                    self._flush_pending_search()
                    self.open_big()
                    return
                if k == Qt.Key_Left and mod == Qt.NoModifier:
                    self.step(-1)
                    return
                if k == Qt.Key_Right and mod == Qt.NoModifier:
                    self.step(1)
                    return
                if k in (Qt.Key_Up, Qt.Key_Down) and mod == Qt.NoModifier:
                    cols = self._grid_column_count()
                    self.step(-cols if k == Qt.Key_Up else cols)
                    return
                if k in (Qt.Key_PageUp, Qt.Key_PageDown) and mod == Qt.NoModifier:
                    gs = self.grid.gridSize()
                    cols = self._grid_column_count()
                    rows_vis = max(1, self.grid.viewport().height() // max(1, gs.height()))
                    delta = cols * rows_vis
                    self.step(-delta if k == Qt.Key_PageUp else delta)
                    return
                if k == Qt.Key_Home and mod == Qt.NoModifier:
                    self._flush_pending_search()
                    if self.model.items:
                        self.grid.setCurrentIndex(self.model.index(0, 0))
                    return
                if k == Qt.Key_End and mod == Qt.NoModifier:
                    self._flush_pending_search()
                    if self.model.items:
                        self.grid.setCurrentIndex(self.model.index(len(self.model.items) - 1, 0))
                    return
        super().keyPressEvent(e)

    def _apply_selection_palette(self):
        """选中与框选配色：由当前激活主题色盘动态派生。"""
        if not hasattr(self, "grid"):
            return
        dark = isDarkTheme()
        r, g, b = CDST.accent_rgb(dark)
        pal = self.grid.palette()
        pal.setColor(QPalette.Highlight, QColor(r, g, b, 56 if not dark else 68))
        pal.setColor(QPalette.HighlightedText, _qc(CDST.c(dark, CDSTT.text)))
        self.grid.setPalette(pal)
        band = getattr(self, "_sel_band", None)
        if band is not None:
            fill = f"rgba({r},{g},{b},{0.10 if not dark else 0.16})"
            edge = f"rgba({r},{g},{b},{0.58 if not dark else 0.65})"
            band.setStyleSheet(
                f"#selBand {{ background: {fill};"
                f" border: 1.5px solid {edge}; border-radius: 6px; }}")
        self.grid.viewport().update()

    def set_layout(self, mode: str = "workbench"):
        """布局已固定为单一形态（用户决定删除三骨架切换）。
        保留此方法仅为 API 兼容（gui-test / audit 引用），幂等无操作。"""
        if not hasattr(self, "lm"):
            return self
        self.lm.apply("workbench")
        return self

    def _sync_titlebar(self):
        """标题栏宽度必须始终等于窗口宽度。

        qframelesswindow 只在基类 resizeEvent 里做这件事；本类重载了 resizeEvent，
        若不显式同步，标题栏会停在初始默认宽度（640），右侧三个按钮就会悬在
        窗口中间——窗口越宽/最大化偏差越大。
        """
        tb = getattr(self, "_titlebar", None)
        if tb is None:
            return
        tb.setGeometry(0, 0, self.width(), tb.height())
        tb.raise_()

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() in (QEvent.ScreenChangeInternal, QEvent.DevicePixelRatioChange):
            if hasattr(self, "thumbs") and hasattr(self.thumbs, "set_dpr"):
                self.thumbs.set_dpr(float(self.devicePixelRatioF()))
        if e.type() == QEvent.WindowStateChange:
            tb = getattr(self, "_titlebar", None)
            if tb is not None and hasattr(tb, "btn_max"):
                tb.btn_max.setText("❐" if self.isMaximized() else "☐")
            minimized = self.isMinimized()
            # 最小化时暂停纯视觉动画定时器，节省后台 CPU；恢复窗口后按活跃状态自动复原
            if minimized:
                for timer in (
                    getattr(self, "_sweep_timer", None),
                    getattr(getattr(self, "delegate", None), "_fx_timer", None),
                    getattr(getattr(self, "delegate", None), "_birth_timer", None),
                    getattr(getattr(self, "dot", None), "_timer", None),
                    getattr(getattr(getattr(self, "folder_bar", None), "wave", None), "_timer", None),
                ):
                    if timer is not None and timer.isActive():
                        timer.stop()
            else:
                self._sync_sweep_timer()
                dot = getattr(self, "dot", None)
                if dot is not None and getattr(dot, "_state", "") == "running" and not dot._timer.isActive():
                    dot._timer.start()
                wave = getattr(getattr(self, "folder_bar", None), "wave", None)
                if wave is not None and wave.isVisible() and self._scan_running() and not wave._timer.isActive():
                    wave._timer.start()

    def resizeEvent(self, e):
        super().resizeEvent(e)          # 基类靠它拉宽标题栏，不能漏
        self._sync_titlebar()           # 双保险：不依赖基类实现
        prev_overlay = getattr(self, "_theme_overlay", None)
        if prev_overlay is not None:
            self._theme_overlay = None
            try:
                prev_overlay.hide()
                prev_overlay.deleteLater()
            except RuntimeError:
                pass
        if hasattr(self, "lm"):
            self.lm.on_resize()         # D3 悬浮胶囊需跟随重定位
        self._sync_grid_overlays()
        if getattr(self, "_preview_path", None):
            self._resize_timer.start()
        if hasattr(self, 'detail_filename'):
            compact = self.height() < 800
            self.detail.layout().setSpacing(6 if compact else 10)
            self.preview.setMinimumHeight(80 if compact else 130)
            self.info.setMinimumHeight(84 if compact else 118)
            self.detail_path.setVisible(True)
            self.lbl_disposal.setVisible(self.width() >= 1200)
        palette = getattr(self, "_palette", None)
        if palette is not None:
            try:
                if palette.isVisible():
                    palette.reposition(self)
            except RuntimeError:
                self._palette = None
        try:
            from cds_widgets import CDSToast
            CDSToast._layout_stack(self)
        except Exception:
            pass

    def _reload_preview_for_size(self):
        if self._preview_path:
            self._pending_preview = self._preview_path
            self._flush_preview()

    def step(self, delta):
        self._flush_pending_search()
        n = len(self.model.items)
        if not n:
            return
        row = self.grid.currentIndex().row()
        row = max(0, min(n - 1, (row if row >= 0 else 0) + delta))
        self.grid.setCurrentIndex(self.model.index(row, 0))
        return self

    def mark_current(self, as_ad):
        self._flush_pending_search()
        if self._scan_running() or self._disposing or self._file_busy:
            return self
        cur = self._current_item()
        if not cur:
            return
        name = Path(cur["path"]).name
        if as_ad:
            self.model.checked.add(cur["path"])
            self.checked = self.model.checked
            if getattr(self, "delegate", None) is not None:
                self.delegate.note_check(cur["path"])
            self.grid.viewport().update()
            self._update_count_label()
            self._sync_lightbox()
            self._log(f"标记广告：{name}")
        else:
            gone = cur["path"]
            self.items = [x for x in self.items if x["path"] != gone]
            self._item_by_path.pop(gone, None)
            self._pending_rows = [x for x in self._pending_rows if x["path"] != gone]
            self.model.checked.discard(gone)
            self.checked = self.model.checked
            if hasattr(self, "_stat_cache"):
                self._stat_cache.pop(gone, None)
            if hasattr(self, "_dim_cache"):
                self._dim_cache.pop(gone, None)
            live_after = {it["path"] for it in self.items}
            self.similar_groups = [
                grp for grp in ([p for p in g if p in live_after] for g in self.similar_groups)
                if len(grp) >= 2
            ]
            self._sim_map = {p: i for i, g in enumerate(self.similar_groups) for p in g}
            self.model.sim_map = self._sim_map
            self.model.sim_groups = self.similar_groups
            self._exit_selected_only_if_empty()
            self.refresh()
            self._reload_reason_filter()
            self._log(f"标记保留：{name}")
        if as_ad:
            self.step(1)
        else:
            self._apply_similar(self.similar_groups, update_status=False)
        return self

    def mark_path(self, path, as_ad, *, toggle_check=False):
        """按路径标记（Lightbox 内处置用）：广告=勾选/可逆取消勾选，保留=移出结果列表。"""
        it = self._get_item(path)
        if not it:
            return self
        if toggle_check:
            if as_ad:
                self.model.checked.add(path)
                self._log(f"标记广告：{Path(path).name}")
            else:
                self.model.checked.discard(path)
                self._log(f"取消标记广告：{Path(path).name}")
            if getattr(self, "delegate", None) is not None:
                self.delegate.note_check(path)
            self.checked = self.model.checked
            self._selection_updated()
            return self
        if as_ad:
            self.model.checked.add(path)
            self.checked = self.model.checked
            if getattr(self, "delegate", None) is not None:
                self.delegate.note_check(path)
            self.grid.viewport().update()
            self._update_count_label()
            self._sync_lightbox()
            self._log(f"标记广告：{Path(path).name}")
        else:
            self.items = [x for x in self.items if x["path"] != path]
            self._item_by_path.pop(path, None)
            self._pending_rows = [x for x in self._pending_rows if x["path"] != path]
            self.model.checked.discard(path)
            self.checked = self.model.checked
            if hasattr(self, "_stat_cache"):
                self._stat_cache.pop(path, None)
            if hasattr(self, "_dim_cache"):
                self._dim_cache.pop(path, None)
            live_after = {x["path"] for x in self.items}
            self.similar_groups = [
                grp for grp in ([p for p in g if p in live_after] for g in self.similar_groups)
                if len(grp) >= 2
            ]
            self._sim_map = {p: i for i, g in enumerate(self.similar_groups) for p in g}
            self.model.sim_map = self._sim_map
            self.model.sim_groups = self.similar_groups
            self._exit_selected_only_if_empty()
            self.refresh()
            self._reload_reason_filter()
            self._apply_similar(self.similar_groups, update_status=False)
            self._log(f"标记保留：{Path(path).name}")
        return self

    def open_big(self):
        """CDS 画廊查看器：暗底 + 滚轮缩放/拖拽平移/双击切换 + ←→/Esc 关闭。"""
        self._flush_pending_search()
        if self._disposing or self._file_busy:
            self._toast('文件操作完成后才能打开大图预览', ok=False)
            return self
        cur = self._current_item()
        if not cur:
            return self
        win = getattr(self, "_big_win", None)
        if win is not None:
            try:
                win.close()
            except RuntimeError:
                pass
        self._big_win = Lightbox(self, cur["path"], parent=self)
        return self

    # ---------- 处置 ----------
    def _current_disposal(self):
        seg = getattr(self, "seg_disposal", None)
        idx = seg.index() if seg is not None else 0
        return {1: "recycle", 2: "delete"}.get(idx, "quarantine")

    def _on_disposal_changed(self, _idx=0):
        if hasattr(self, "cfg"):
            mode = self._current_disposal()
            if self.cfg.get("disposal") != mode:
                self.cfg["disposal"] = mode
                try:
                    af.save_config(self.cfg)
                except Exception:
                    pass
        self._update_count_label()

    def execute_disposal(self):
        if self._disposing or self._file_busy:
            return self
        if hasattr(self, "_search_timer") and self._search_timer.isActive():
            self.refresh()
        checked_items = [it for it in self.items if it["path"] in self.checked]
        if not checked_items:
            self._info("提示", "请先勾选要处置的图片（点卡片左上圆圈或按空格）")
            return
        if self._scan_running():
            self._info("提示", "扫描正在进行，请等扫描结束或先取消再处置\n（处置会让正在分析的文件消失，结果不可信）")
            return
        mode = self._current_disposal()
        # 处置前影响预览：按判定分类计数 + 总大小
        n_ad = sum(1 for it in checked_items if it["verdict"] == "ad")
        n_su = sum(1 for it in checked_items if it["verdict"] == "suspect")
        n_er = len(checked_items) - n_ad - n_su
        total_bytes = 0
        for it in checked_items:
            st = self._stat(it["path"])
            if st:
                total_bytes += st[0]
        size_mb = total_bytes / 1048576
        breakdown = f"共 {len(checked_items)} 张（广告 {n_ad} / 疑似 {n_su}" + \
                    (f" / 异常 {n_er}" if n_er else "") + f"）· 总大小 {size_mb:.1f} MB"
        visible = {it['path'] for it in self.model.items}
        hidden = sum(it['path'] not in visible for it in checked_items)
        if hidden:
            breakdown += f'\n其中 {hidden} 张被当前筛选隐藏，也会参与本次处置。'
        if mode == "delete" and not self._ask(
                "危险操作", f"{breakdown}\n将永久删除，不可恢复！\n确定继续？"):
            return
        roots = self.get_roots()
        q_root = None
        if mode == "quarantine":
            q_root = self._quarantine_root()
            if not self._ask("隔离确认",
                             f"{breakdown}\n将移动到\n{q_root}\n（可随时恢复 / 撤销）\n继续？"):
                return
        elif mode == "recycle":
            if not self._ask("回收站确认",
                             f"{breakdown}\n将移入系统回收站（可从回收站还原）\n继续？"):
                return
        if self._big_win is not None:
            try:
                self._big_win.close()
            except RuntimeError:
                pass
            self._big_win = None
        self.btn_scan.setEnabled(False)
        self.btn_dispose.setEnabled(False)
        self.btn_restore.setEnabled(False)
        self.set_status("处置中…")
        self._disposing = True
        self._sync_actions()

        def work():
            moved, errors, ok_paths, ok_dsts = 0, [], [], []
            try:
                if mode == "quarantine":
                    moved, errors, ok_paths = af.apply_quarantine(
                        checked_items, roots, q_root, af.log_jsonl, dst_out=ok_dsts)
                elif mode == "recycle":
                    moved, errors, ok_paths = af.apply_recycle(checked_items, af.log_jsonl)
                else:
                    moved, errors, ok_paths = af.apply_delete(checked_items, af.log_jsonl)
            except Exception as e:
                errors.append(str(e))
            finally:
                self.scan_q.put(("disposed", (mode, moved, errors, ok_paths,
                                              str(q_root) if q_root else None, ok_dsts)))

        th = threading.Thread(target=work, daemon=True)
        self._dispose_thread = th
        th.start()
        return self

    def open_quarantine_dir(self):
        q_root = self._quarantine_root()
        if (not q_root.exists()
                and self._quarantine_override is None
                and not str(self.cfg.get('quarantine_dir', '') or '').strip()):
            for loc in reversed(list(self.cfg.get('quarantine_locations', []))):
                if not loc:
                    continue
                cand = Path(loc)
                if cand.exists():
                    q_root = cand
                    break
        if not q_root.exists():
            self._info("提示", f"隔离目录还不存在：\n{q_root}\n（执行一次隔离处置后会自动创建）")
            return self
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(q_root)))
        return self

    def _refresh_undo_batch(self):
        if not self._undo_batch:
            return
        q_root_str, srcs = self._undo_batch
        dsts = self._undo_dsts
        try:
            entries = af.list_quarantine(Path(q_root_str))
        except Exception:
            return
        if dsts and len(dsts) == len(srcs):
            live = {os.path.normcase(str(e.get("dst", ""))) for e in entries}
            pairs = [(s, d) for s, d in zip(srcs, dsts) if os.path.normcase(str(d)) in live]
            if pairs:
                self._undo_batch = (q_root_str, [s for s, _ in pairs])
                self._undo_dsts = [d for _, d in pairs]
            else:
                self._undo_batch = None
                self._undo_dsts = None
        else:
            live = {os.path.normcase(str(e.get("src", ""))) for e in entries}
            remain = [s for s in srcs if os.path.normcase(str(s)) in live]
            self._undo_batch = (q_root_str, remain) if remain else None
            self._undo_dsts = None

    def undo_disposal(self):
        """撤销上一次隔离处置：按 manifest 把该批文件移回原位置。"""
        if not self._undo_batch or self._disposing or self._file_busy or self._scan_running():
            return self
        q_root_str, srcs = self._undo_batch
        srcs = list(srcs)
        exact_dsts = list(self._undo_dsts) if (self._undo_dsts and len(self._undo_dsts) == len(srcs)) else None
        if not srcs:
            self._undo_batch = None
            self._undo_dsts = None
            self._sync_actions()
            return self
        if not self._ask("撤销处置", f"将把上次隔离的 {len(srcs)} 张图移回原位置\n继续？"):
            return self
        if self._big_win is not None:
            try:
                self._big_win.close()
            except RuntimeError:
                pass
            self._big_win = None
        undo_scan_id = getattr(self, "_undo_scan_id", None)
        self.btn_undo.setEnabled(False)
        self._undo_batch = None
        self._undo_dsts = None
        self._undo_scan_id = None
        self._disposing = True
        self._sync_actions()

        def work():
            retry_batch = None
            retry_dsts = None
            try:
                q_root = Path(q_root_str)
                if exact_dsts is not None:
                    dsts = exact_dsts
                    src_by_dst = {os.path.normcase(str(d)): s for s, d in zip(srcs, dsts)}
                else:
                    entries = af.list_quarantine(q_root)
                    want = set()
                    for s in srcs:
                        try:
                            want.add(os.path.normcase(str(Path(s).resolve())))
                        except OSError:
                            want.add(os.path.normcase(str(s)))
                    matched = [e for e in entries if os.path.normcase(str(e.get("src", ""))) in want]
                    dsts = [e["dst"] for e in matched]
                    src_by_dst = {os.path.normcase(str(e["dst"])): e["src"] for e in matched}
                restored, errors = af.restore_quarantine_items(q_root, dsts, af.log_jsonl)
                if errors:
                    try:
                        live = {
                            os.path.normcase(str(e.get("dst", "")))
                            for e in af.list_quarantine(q_root)
                            if e.get("exists", False)
                        }
                        remain_dsts = [d for d in dsts if os.path.normcase(str(d)) in live]
                        if remain_dsts:
                            retry_batch = (q_root_str, [src_by_dst.get(os.path.normcase(str(d)), d) for d in remain_dsts])
                            retry_dsts = remain_dsts
                    except Exception:
                        retry_batch = (q_root_str, srcs)
                        retry_dsts = exact_dsts
            except Exception as e:
                restored, errors = 0, [str(e)]
                retry_batch = (q_root_str, srcs)
                retry_dsts = exact_dsts
            finally:
                self.scan_q.put(("restored", (restored, errors, retry_batch, retry_dsts, srcs, undo_scan_id)))

        th = threading.Thread(target=work, daemon=True)
        self._dispose_thread = th
        th.start()
        self.set_status(f"正在撤销隔离（{len(srcs)} 张）…", role="clay")
        self._log(f"撤销上次隔离处置（{len(srcs)} 张）", update_status=False)
        return self

    def restore_ui(self):
        """隔离区管理：查看 / 还原选中 / 彻底删除 / 全部还原。"""
        if self._disposing or self._file_busy or self._scan_running():
            self._toast('请在当前任务完成后打开隔离区管理', ok=False)
            return self
        self._close_lightbox_if_open()
        q_root = self._quarantine_root()
        if (self._quarantine_override is None
                and not str(self.cfg.get('quarantine_dir', '') or '').strip()
                and not af._quarantine_has_records(q_root)):
            for loc in reversed(list(self.cfg.get('quarantine_locations', []))):
                if not loc:
                    continue
                cand = Path(loc)
                if af._quarantine_has_records(cand):
                    q_root = cand
                    break
        dlg = QuarantineDialog(self, q_root)
        self._qdlg = dlg
        try:
            dlg.exec()
        finally:
            self._qdlg = None
            dlg.deleteLater()
        return self

    def open_history(self):
        self._close_lightbox_if_open()
        dlg = HistoryDialog(self)
        self._hdlg = dlg
        try:
            dlg.exec()
        finally:
            self._hdlg = None
            dlg.deleteLater()
        return self

    def export_report(self):
        """导出当前筛选后的结果为 CSV（Excel 可直接打开，带 BOM）。"""
        if hasattr(self, "_search_timer") and self._search_timer.isActive():
            self.refresh()
        items = self.model.items
        if not items:
            self._info("提示", "当前没有可导出的结果")
            return self
        default = f"广告图过滤报告_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        path, _ok = QFileDialog.getSaveFileName(self, "导出报告", default, "CSV 文件 (*.csv)")
        if not path:
            return self
        def _csv_cell(val):
            s = str(val).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
            return ("'" + s) if s.lstrip(" \t").startswith(("=", "+", "-", "@")) else s

        import csv
        try:
            norm_roots = [af._norm_root(r) for r in self.get_roots()]
            root_names = self._root_display_names(norm_roots)
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["文件名", "路径", "所在文件夹", "判定", "分数", "命中原因"])
                for it in items:
                    self._ensure_folder_label(it, norm_roots, root_names)
                    reason_parts = []
                    for h in it.get("reasons", []):
                        lbl = h.get("label", "")
                        det = h.get("detail", "")
                        if h.get("type") == "qr" and det and det not in lbl:
                            reason_parts.append(f"{lbl}（{det}）")
                        elif lbl:
                            reason_parts.append(lbl)
                    reasons = "; ".join(reason_parts)
                    w.writerow([_csv_cell(Path(it["path"]).name), _csv_cell(it["path"]),
                                _csv_cell(it.get("_folder", "")),
                                VERDICT_TEXT.get(it["verdict"], it["verdict"]),
                                f"{it.get('score', 0):.0f}", _csv_cell(reasons)])
        except OSError as exc:
            self._info("导出失败", f"无法写入文件：\n{path}\n{exc}")
            self._log(f"导出报告失败：{exc}")
            return self
        self._toast(f"已导出 {len(items)} 条到 {Path(path).name}")
        self._log(f"导出报告：{path}（{len(items)} 条）")
        return self


# ================================================================ 配置弹窗
class FolderDropList(ListWidget):
    """可拖入文件夹并支持键盘删除的列表。"""

    itemsRemoved = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            selected = list(self.selectedItems())
            if selected:
                for it in selected:
                    self.takeItem(self.row(it))
                self.itemsRemoved.emit()
            e.accept()
            return
        super().keyPressEvent(e)

    def dragEnterEvent(self, e):
        if af.collect_dirs(e.mimeData()):
            e.acceptProposedAction()
        else:
            super().dragEnterEvent(e)

    def dragMoveEvent(self, e):
        if af.collect_dirs(e.mimeData()):
            e.acceptProposedAction()
        else:
            super().dragMoveEvent(e)

    def dropEvent(self, e):
        dirs = af.collect_dirs(e.mimeData())
        if not dirs:
            super().dropEvent(e)
            return
        existing = {os.path.normcase(af._norm_root(self.item(i).data(Qt.UserRole)))
                    for i in range(self.count()) if self.item(i).data(Qt.UserRole)}
        added = 0
        dup = 0
        for d in dirs:
            norm = af._norm_root(d)
            key = os.path.normcase(norm)
            if key in existing:
                dup += 1
                continue
            existing.add(key)
            it = QListWidgetItem(norm)
            it.setData(Qt.UserRole, norm)
            it.setToolTip(norm)
            self.addItem(it)
            added += 1
        app_win = getattr(self.window(), "app", None)
        if app_win is not None and hasattr(app_win, "_toast"):
            if dup:
                msg = f"已跳过 {dup} 个重复文件夹" + (f"，新增 {added} 个" if added else "")
                app_win._toast(msg, ok=bool(added))
            elif added:
                app_win._toast(f"已添加 {added} 个文件夹", ok=True)
        if added and hasattr(self.window(), "btn_rm"):
            try:
                self.window().btn_rm.setEnabled(bool(self.selectedItems()))
            except RuntimeError:
                pass
        e.acceptProposedAction()


class ConfigDialog(WorkbenchDialog):
    """扫描设置：文件夹 + 识别方式 + 线程 + 规则入口。"""

    def __init__(self, app, cfg):
        super().__init__(app)
        self.app = app
        self.cfg = cfg
        self.resizable = True
        self.preferred_width = 880
        self.min_width = 680
        self.min_height = 480

        self.viewLayout.addWidget(SubtitleLabel("扫描设置", self.widget))
        tip = CaptionLabel("按工作流程整理扫描、识别与文件处置选项。保存后生效。", self.widget)
        tip.setWordWrap(True)
        self.viewLayout.addWidget(tip)

        from dialog_ui import section, navigation
        folders, folder_layout = section('扫描目录', '可添加多个目录，也可直接将文件夹拖入下方列表。', self)
        recognition, recognition_layout = section('识别选项', '按需要开启识别方式，并调整扫描性能。', self)
        storage, storage_layout = section('隔离与配置', '指定文件隔离位置，或导入、导出配置。', self)
        self.folder_list = FolderDropList(self.widget)
        for r in app.get_roots():
            norm_r = af._norm_root(r)
            it = QListWidgetItem(norm_r)
            it.setData(Qt.UserRole, norm_r)
            it.setToolTip(norm_r)
            self.folder_list.addItem(it)
        self.folder_list.setMinimumHeight(210)
        self.folder_list.setTextElideMode(Qt.ElideMiddle)
        self.folder_list.setAcceptDrops(True)
        self.folder_list.itemDoubleClicked.connect(self._open_folder_item)
        folder_layout.addWidget(self.folder_list, 1)
        frow = QHBoxLayout()
        b_add = TransparentPushButton(FIF.FOLDER_ADD, "添加文件夹", self.widget)
        b_add.clicked.connect(self._add)
        self.btn_rm = TransparentPushButton(FIF.REMOVE, "移除选中", self.widget)
        self.btn_rm.setEnabled(False)
        self.btn_rm.clicked.connect(self._rm)
        self.folder_list.itemSelectionChanged.connect(
            lambda: self.btn_rm.setEnabled(bool(self.folder_list.selectedItems())))
        self.folder_list.itemsRemoved.connect(
            lambda: self.btn_rm.setEnabled(bool(self.folder_list.selectedItems())))
        b_rules = TransparentPushButton(FIF.SETTING, "规则管理…", self.widget)
        b_rules.clicked.connect(self._open_rules)
        b_exp = TransparentPushButton(FIF.SAVE, "导出配置", self.widget)
        b_exp.setToolTip("把当前配置（含规则词库）保存为 JSON，可分享给另一台机器")
        b_exp.clicked.connect(self._export_cfg)
        b_imp = TransparentPushButton(FIF.FOLDER_ADD, "导入配置", self.widget)
        b_imp.setToolTip("从 JSON 文件导入配置（覆盖当前配置并立即保存）")
        b_imp.clicked.connect(self._import_cfg)
        for b in (b_add, self.btn_rm):
            frow.addWidget(b)
        frow.addStretch(1)
        folder_layout.addLayout(frow)

        recognition_layout.addWidget(CaptionLabel("识别方式", self.widget))
        crow = QHBoxLayout()
        self.cb_fn = CheckBox("文件名", self.widget)
        self.cb_fn.setChecked(cfg.get("_enable_filename", True))
        self.cb_shape = CheckBox("形状", self.widget)
        self.cb_shape.setChecked(cfg.get("_enable_shape", True))
        self.cb_qr = CheckBox("二维码", self.widget)
        self.cb_qr.setChecked(cfg.get("qr", {}).get("enabled", af.DEFAULT_CONFIG["qr"]["enabled"]))
        self.cb_ocr = CheckBox("OCR 文字", self.widget)
        self.cb_ocr.setChecked(cfg.get("ocr", {}).get("enabled", af.DEFAULT_CONFIG["ocr"]["enabled"]))
        self.cb_sim = CheckBox("相似聚类", self.widget)
        self.cb_sim.setChecked(cfg.get("phash", {}).get("enabled", True))
        for c in (self.cb_fn, self.cb_shape, self.cb_qr, self.cb_ocr, self.cb_sim):
            crow.addWidget(c)
        crow.addStretch(1)
        recognition_layout.addLayout(crow)

        orow = QHBoxLayout()
        orow.addWidget(CaptionLabel("全图兜底", self.widget))
        self.ocr_scope = ComboBox(self.widget)
        self.ocr_scope.addItems(["条带优先（快）", "条带+全图兜底（稳）"])
        self.ocr_scope.setCurrentIndex(1 if cfg.get("ocr", {}).get("full_image_if_nothing", True) else 0)
        self.ocr_scope.setToolTip("未达到广告高阈值时补扫全图，以识别中央水印")
        self.ocr_scope.setMinimumWidth(190)
        orow.addWidget(self.ocr_scope)
        orow.addStretch(1)
        recognition_layout.addLayout(orow)
        orow = QHBoxLayout()
        orow.addWidget(CaptionLabel("线程", self.widget))
        self.cb_workers = ComboBox(self.widget)
        self.cb_workers.addItems([str(i) for i in range(1, 17)])
        self.cb_workers.setMinimumWidth(84)
        self.cb_workers.setCurrentIndex(max(0, min(15, int(cfg.get("workers", 4)) - 1)))
        orow.addWidget(self.cb_workers)
        orow.addStretch(1)
        recognition_layout.addLayout(orow)

        from PySide6.QtWidgets import QSpinBox
        advanced = QHBoxLayout()
        advanced.addWidget(CaptionLabel('相似距离阈值', self.widget))
        self.sim_threshold = QSpinBox(self.widget)
        self.sim_threshold.setRange(0, 64)
        self.sim_threshold.setValue(int(cfg.get('phash', {}).get('threshold', 6)))
        self.sim_threshold.setToolTip('dHash 距离；越小越严格。修改后下次扫描生效。')
        advanced.addWidget(self.sim_threshold)
        advanced.addStretch()
        limit = min(os.cpu_count() or 4, 16)
        recognition_layout.addLayout(advanced)

        from PySide6.QtWidgets import QGridLayout
        thresholds_grid = QGridLayout()
        thresholds_grid.setContentsMargins(0, 2, 0, 2)
        thresholds_grid.setHorizontalSpacing(14)
        thresholds_grid.setVerticalSpacing(6)
        thresholds_grid.addWidget(CaptionLabel('最小短边 (px)', self.widget), 0, 0)
        self.shape_min_side = QSpinBox(self.widget)
        self.shape_min_side.setRange(1, 100000)
        self.shape_min_side.setValue(int(cfg.get('shape', {}).get('min_side', 300)))
        self.shape_min_side.setToolTip('宽或高小于该像素值的图片标为疑似')
        thresholds_grid.addWidget(self.shape_min_side, 1, 0)

        thresholds_grid.addWidget(CaptionLabel('横条长宽比', self.widget), 0, 1)
        self.shape_max_ratio = QDoubleSpinBox(self.widget)
        self.shape_max_ratio.setDecimals(1)
        self.shape_max_ratio.setSingleStep(0.5)
        self.shape_max_ratio.setRange(1.0, 100000.0)
        self.shape_max_ratio.setValue(float(cfg.get('shape', {}).get('max_ratio_hard', 8.0)))
        self.shape_max_ratio.setToolTip('横向长宽比达到该阈值时记疑并继续查找证据')
        thresholds_grid.addWidget(self.shape_max_ratio, 1, 1)

        thresholds_grid.addWidget(CaptionLabel('OCR 广告阈值', self.widget), 0, 2)
        self.ocr_score_high = QDoubleSpinBox(self.widget)
        self.ocr_score_high.setDecimals(1)
        self.ocr_score_high.setSingleStep(0.5)
        self.ocr_score_high.setRange(0.1, 1000000.0)
        self.ocr_score_high.setValue(float(cfg.get('ocr', {}).get('score_high', 6.0)))
        self.ocr_score_high.setToolTip('OCR 命中总分达到该阈值时直接判为广告')
        thresholds_grid.addWidget(self.ocr_score_high, 1, 2)
        for col_idx in range(3):
            thresholds_grid.setColumnStretch(col_idx, 1)
        recognition_layout.addLayout(thresholds_grid)

        self._worker_limit = limit
        self._worker_limit_hint = CaptionLabel(f'本机实际并行上限 {limit} 线程', self.widget)
        self.cb_workers.currentIndexChanged.connect(lambda _=0: self._sync_worker_hint())
        recognition_layout.addWidget(self._worker_limit_hint)
        recognition_layout.addWidget(b_rules, 0, Qt.AlignLeft)
        recognition_layout.addStretch()

        from PySide6.QtWidgets import QLineEdit
        storage_layout.addWidget(CaptionLabel('隔离目录', self))
        self.quarantine_path = QLineEdit(self)
        self.quarantine_path.setPlaceholderText('留空：使用扫描盘的 _广告隔离 目录')
        self.quarantine_path.setText(cfg.get('quarantine_dir', ''))
        self.quarantine_path.setMinimumHeight(36)
        storage_layout.addWidget(self.quarantine_path)
        qrow = QHBoxLayout()
        choose = PushButton('选择目录…', self)
        choose.clicked.connect(self._choose_quarantine)
        reset = PushButton('恢复默认', self)
        reset.clicked.connect(self.quarantine_path.clear)
        qrow.addWidget(choose)
        qrow.addWidget(reset)
        qrow.addStretch()
        storage_layout.addLayout(qrow)
        hint = CaptionLabel('更改目录只影响之后的隔离操作，不移动已有文件。\n旧隔离区仍可在“隔离区管理”中切换打开；隔离目录会自动跳过扫描。', self)
        hint.setWordWrap(True)
        storage_layout.addWidget(hint)
        storage_layout.addSpacing(16)
        storage_layout.addWidget(CaptionLabel('配置备份', self))
        backup = QHBoxLayout()
        backup.addWidget(b_exp)
        backup.addWidget(b_imp)
        backup.addStretch()
        storage_layout.addLayout(backup)
        storage_layout.addStretch()

        appearance, appearance_layout = section('外观与主题', '自定义主题色盘、明暗外观与卡片网格密度，保存后立即生效。', self)
        prow = QHBoxLayout()
        prow.addWidget(CaptionLabel('主题色盘', self))
        self.cb_palette = ComboBox(self)
        self._palette_keys = list(CDST.PALETTE_ORDER)
        for key in self._palette_keys:
            spec = CDST.PALETTES[key]
            self.cb_palette.addItem(f"{spec['name']}（{spec['desc']}）")
        cur_pal = cfg.get('ui_palette', CDST.DEFAULT_PALETTE)
        self.cb_palette.setCurrentIndex(self._palette_keys.index(cur_pal) if cur_pal in self._palette_keys else 0)
        prow.addWidget(self.cb_palette, 1)
        appearance_layout.addLayout(prow)

        trow = QHBoxLayout()
        trow.addWidget(CaptionLabel('明暗外观', self))
        self.cb_theme = ComboBox(self)
        self.cb_theme.addItems(['浅色模式', '深色模式'])
        self.cb_theme.setMinimumWidth(116)
        self.cb_theme.setCurrentIndex(1 if cfg.get('ui_theme', 'light') == 'dark' else 0)
        trow.addWidget(self.cb_theme)
        trow.addStretch(1)
        appearance_layout.addLayout(trow)

        drow = QHBoxLayout()
        drow.addWidget(CaptionLabel('卡片密度', self))
        self.cb_density = ComboBox(self)
        self.cb_density.setMinimumWidth(168)
        self._density_keys = list(CDST.DENSITY_ORDER)
        for key in self._density_keys:
            spec = CDST.DENSITIES[key]
            self.cb_density.addItem(f"{spec['label']}（{spec['card_w']}×{spec['card_h']}）")
        cur_dens = cfg.get('ui_density', CDST.DEFAULT_DENSITY)
        self.cb_density.setCurrentIndex(self._density_keys.index(cur_dens) if cur_dens in self._density_keys else 0)
        drow.addWidget(self.cb_density)
        drow.addStretch(1)
        appearance_layout.addLayout(drow)
        appearance_layout.addStretch()

        self.viewLayout.addWidget(navigation(self, [
            ('扫描目录', folders), ('识别选项', recognition), ('隔离与配置', storage), ('外观与主题', appearance)]), 1)

        self.yesButton.setText("保存")
        self.cancelButton.setText("关闭")
        self.cb_shape.stateChanged.connect(lambda _=0: self._sync_option_states())
        self.cb_ocr.stateChanged.connect(lambda _=0: self._sync_option_states())
        self.cb_sim.stateChanged.connect(lambda _=0: self._sync_option_states())
        self._sync_option_states()
        from workbench_ui import style_dialog
        style_dialog(self)

    def _sync_worker_hint(self):
        limit = getattr(self, '_worker_limit', min(os.cpu_count() or 4, 16))
        chosen = self.cb_workers.currentIndex() + 1
        if chosen > limit:
            self._worker_limit_hint.setText(f'已选 {chosen} 线程（超过本机并行上限 {limit}，运行时将自动收敛至 {limit}）')
        else:
            self._worker_limit_hint.setText(f'本机实际并行上限 {limit} 线程')

    def _sync_option_states(self):
        shape_on = self.cb_shape.isChecked()
        ocr_on = self.cb_ocr.isChecked()
        sim_on = self.cb_sim.isChecked()
        self.shape_min_side.setEnabled(shape_on)
        self.shape_max_ratio.setEnabled(shape_on)
        self.ocr_scope.setEnabled(ocr_on)
        self.ocr_score_high.setEnabled(ocr_on)
        self.sim_threshold.setEnabled(sim_on)
        if hasattr(self, '_worker_limit_hint'):
            self._sync_worker_hint()

    def _reload_controls(self):
        cfg = self.cfg
        self.cb_fn.setChecked(cfg.get('_enable_filename', True))
        self.cb_shape.setChecked(cfg.get('_enable_shape', True))
        self.cb_qr.setChecked(cfg['qr']['enabled'])
        self.cb_ocr.setChecked(cfg['ocr']['enabled'])
        self.cb_sim.setChecked(cfg['phash']['enabled'])
        self.sim_threshold.setValue(int(cfg['phash']['threshold']))
        self.shape_min_side.setValue(int(cfg['shape']['min_side']))
        self.shape_max_ratio.setValue(float(cfg['shape']['max_ratio_hard']))
        self.ocr_score_high.setValue(float(cfg['ocr']['score_high']))
        self.ocr_scope.setCurrentIndex(int(bool(cfg['ocr']['full_image_if_nothing'])))
        self.cb_workers.setCurrentIndex(max(0, min(15, int(cfg['workers']) - 1)))
        self.quarantine_path.setText(cfg.get('quarantine_dir', ''))
        cur_pal = cfg.get('ui_palette', CDST.DEFAULT_PALETTE)
        self.cb_palette.setCurrentIndex(self._palette_keys.index(cur_pal) if cur_pal in self._palette_keys else 0)
        self.cb_theme.setCurrentIndex(1 if cfg.get('ui_theme', 'light') == 'dark' else 0)
        cur_dens = cfg.get('ui_density', CDST.DEFAULT_DENSITY)
        self.cb_density.setCurrentIndex(self._density_keys.index(cur_dens) if cur_dens in self._density_keys else 0)
        self._sync_option_states()

    def _form_config(self):
        data = copy.deepcopy(self.cfg)
        data['_enable_filename'] = self.cb_fn.isChecked()
        data['_enable_shape'] = self.cb_shape.isChecked()
        data['qr']['enabled'] = self.cb_qr.isChecked()
        data['ocr']['enabled'] = self.cb_ocr.isChecked()
        data['ocr']['full_image_if_nothing'] = self.ocr_scope.currentIndex() == 1
        data['ocr']['score_high'] = round(float(self.ocr_score_high.value()), 2)
        data['shape']['min_side'] = self.shape_min_side.value()
        data['shape']['max_ratio_hard'] = round(float(self.shape_max_ratio.value()), 2)
        data['phash'].update(enabled=self.cb_sim.isChecked(), threshold=self.sim_threshold.value())
        data['workers'] = self.cb_workers.currentIndex() + 1
        data['quarantine_dir'] = self.quarantine_path.text().strip()
        data['ui_palette'] = self._palette_keys[max(0, self.cb_palette.currentIndex())]
        data['ui_theme'] = 'dark' if self.cb_theme.currentIndex() == 1 else 'light'
        data['ui_density'] = self._density_keys[max(0, self.cb_density.currentIndex())]
        return data

    def _open_folder_item(self, item):
        p = item.data(Qt.UserRole) or item.text()
        if p and Path(p).exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))
        else:
            self.app._toast('文件夹已不存在', ok=False)

    def _choose_quarantine(self):
        directory = QFileDialog.getExistingDirectory(self, '选择隔离目录', self.quarantine_path.text())
        if directory:
            self.quarantine_path.setText(directory)

    @staticmethod
    def _validate_quarantine(data):
        raw = data.get('quarantine_dir', '')
        if not isinstance(raw, str):
            raise ValueError('隔离目录须为路径文本')
        cleaned = raw.strip()
        # 兼容 Windows「复制文件地址」产生的成对首尾引号
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
            cleaned = cleaned[1:-1].strip()
        if not cleaned:
            data['quarantine_dir'] = ''
            return
        directory = Path(cleaned).expanduser()
        if not directory.is_absolute():
            raise ValueError('请选择完整的隔离目录路径')
        try:
            directory = directory.resolve()
            if directory.anchor and not Path(directory.anchor).exists():
                raise ValueError('所选隔离目录所在磁盘不存在')
            if directory == Path(directory.anchor) or (directory.exists() and not directory.is_dir()):
                raise ValueError('请选择一个文件夹作为隔离目录，不能使用磁盘根目录或文件')
        except OSError as exc:
            raise ValueError(f'隔离目录路径包含非法字符或无法访问：{exc}') from exc
        data['quarantine_dir'] = str(directory)

    def _add(self):
        d = QFileDialog.getExistingDirectory(self, "选择要扫描的文件夹")
        if not d:
            return
        norm = af._norm_root(d)
        key = os.path.normcase(norm)
        existing = {os.path.normcase(af._norm_root(self.folder_list.item(i).data(Qt.UserRole)))
                    for i in range(self.folder_list.count()) if self.folder_list.item(i).data(Qt.UserRole)}
        if key in existing:
            self.show_toast('所选文件夹已在列表中', 'warn')
            return
        it = QListWidgetItem(norm)
        it.setData(Qt.UserRole, norm)
        it.setToolTip(norm)
        self.folder_list.addItem(it)
        self.folder_list.setCurrentItem(it)
        self.folder_list.scrollToItem(it)

    def _rm(self):
        for it in self.folder_list.selectedItems():
            self.folder_list.takeItem(self.folder_list.row(it))
        self.btn_rm.setEnabled(bool(self.folder_list.selectedItems()))

    def _open_rules(self):
        override = round(float(self.ocr_score_high.value()), 2) if hasattr(self, "ocr_score_high") else None
        dlg = self.app.build_rule_editor(parent=self, score_high_override=override)
        try:
            dlg.exec()
        finally:
            dlg.deleteLater()

    def _export_cfg(self):
        path, _ok = QFileDialog.getSaveFileName(self, "导出配置", "ad_filter_config.json",
                                                "JSON 文件 (*.json)")
        if not path:
            return
        try:
            data = {k: v for k, v in self._form_config().items() if not k.startswith("_last_")}
            self._validate_quarantine(data)
            data = af.normalize_config(data)
            af._write_json_atomic(Path(path), data)
            self.show_toast(f'已导出：{Path(path).name}', 'ok')
        except Exception as e:
            self.show_toast(f'导出失败：{e}', 'err')

    def _import_cfg(self):
        path, _ok = QFileDialog.getOpenFileName(self, "导入配置", "", "JSON 文件 (*.json)")
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            if not isinstance(data, dict) or "ocr_keywords" not in data:
                raise ValueError("不是有效的广告图过滤配置（缺少 ocr_keywords）")
            merged = af.normalize_config({k: v for k, v in data.items() if not k.startswith('_last_')})
            if not 1 <= int(merged['workers']) <= 16:
                raise ValueError('线程须在 1–16 范围内')
            if not 0 <= int(merged['phash']['threshold']) <= 64:
                raise ValueError('相似距离须在 0–64 范围内')
            for key in ('strip_ratio', 'max_dim', 'score_high'):
                if float(merged['ocr'][key]) <= 0:
                    raise ValueError(f'OCR 参数 {key} 须大于 0')
            def _anchor_exists(p: str) -> bool:
                try:
                    anchor = Path(p).expanduser().anchor
                    return not anchor or Path(anchor).exists()
                except OSError:
                    return False

            fallback_q = False
            qdir = merged.get('quarantine_dir', '')
            if qdir.strip() and not _anchor_exists(qdir.strip()):
                merged['quarantine_dir'] = ''
                fallback_q = True
            self._validate_quarantine(merged)
            locations = [
                p for p in merged.get('quarantine_locations', [])
                if isinstance(p, str) and Path(p).is_absolute() and _anchor_exists(p)
            ]
            old_qdir = str(self.cfg.get('quarantine_dir', '') or '').strip()
            old = str(self.app._quarantine_root())
            dedup_locs = []
            seen_locs = set()
            candidates = list(self.cfg.get('quarantine_locations', [])) + locations
            if old_qdir or merged.get('quarantine_dir', '') != old_qdir or Path(old).exists():
                candidates.append(old)
            for loc in candidates:
                if not loc:
                    continue
                norm_loc = af._norm_root(loc)
                k = os.path.normcase(norm_loc)
                if k not in seen_locs:
                    seen_locs.add(k)
                    dedup_locs.append(norm_loc)
            merged['quarantine_locations'] = dedup_locs
            af.save_config(merged)
        except Exception as e:
            self.show_toast(f'导入失败：{e}', 'err')
            return
        old_phash = copy.deepcopy(self.cfg.get('phash', {}))
        # 原地更新（app.cfg 引用不变）并立即落盘；界面控件与当前对话框主题同步更新
        self.cfg.clear()
        self.cfg.update(merged)
        self._reload_controls()
        new_theme = merged.get("ui_theme")
        if new_theme in ("light", "dark") and new_theme != self.app.theme:
            setTheme(Theme.DARK if new_theme == "dark" else Theme.LIGHT)
            self.app.theme = new_theme
        self.app.set_palette(merged.get("ui_palette", CDST.DEFAULT_PALETTE), save=False)
        self.app.set_density(merged.get("ui_density", CDST.DEFAULT_DENSITY), save=False)
        if hasattr(self.app, "seg_disposal"):
            d_idx = {'quarantine': 0, 'recycle': 1, 'delete': 2}.get(merged.get('disposal', 'quarantine'), 0)
            self.app.seg_disposal.set_index(d_idx, animate=False)
        self._sync_similar_after_change(old_phash, merged.get('phash', {}))
        from dialog_ui import refresh_dialog_theme
        refresh_dialog_theme(self)
        msg = "配置和当前设置控件已同步更新" + ("（原隔离盘符在本机不存在，已切回默认）" if fallback_q else "")
        self.show_toast(f'已导入：{msg}', 'ok')

    def _sync_similar_after_change(self, old_phash: dict, new_phash: dict):
        old_on = bool((old_phash or {}).get('enabled', True))
        old_thr = int((old_phash or {}).get('threshold', 6))
        new_on = bool((new_phash or {}).get('enabled', True))
        new_thr = int((new_phash or {}).get('threshold', 6))
        if not new_on:
            self.app._sim_generation += 1
            if hasattr(self.app, '_sim_cancel'):
                self.app._sim_cancel.set()
            self.app._apply_similar([], update_status=False)
        elif (not old_on or new_thr != old_thr) and len(self.app.items) >= 2:
            self.app._start_similar()

    def validate(self):
        roots = [self.folder_list.item(i).data(Qt.UserRole) for i in range(self.folder_list.count())]
        data = self._form_config()
        if not (data.get('_enable_filename', True) or data.get('_enable_shape', True)
                or data.get('qr', {}).get('enabled', True) or data.get('ocr', {}).get('enabled', True)):
            self.navigation.setCurrentRow(1)
            self.app._info('识别选项无效', '请至少启用一种识别方式。')
            return False
        try:
            self._validate_quarantine(data)
        except (ValueError, OSError) as e:
            self.navigation.setCurrentRow(2)
            self.app._info('隔离目录无效', str(e))
            return False
        old_qdir = str(self.cfg.get('quarantine_dir', '') or '').strip()
        old = str(self.app._quarantine_root())
        known = []
        seen_locs = set()
        candidates = list(self.cfg.get('quarantine_locations', []))
        if old_qdir or data['quarantine_dir'] != old_qdir or Path(old).exists():
            candidates.append(old)
        for loc in candidates:
            if not loc:
                continue
            norm_loc = af._norm_root(loc)
            k = os.path.normcase(norm_loc)
            if k not in seen_locs:
                seen_locs.add(k)
                known.append(norm_loc)
        data['quarantine_locations'] = known
        try:
            af.save_config(data)
        except OSError as e:
            self.app._info('保存设置失败', str(e))
            return False
        old_roots = list(self.app._roots)
        dedup_roots = []
        seen_roots = set()
        for r in roots:
            if not r:
                continue
            norm = af._norm_root(r)
            key = os.path.normcase(norm)
            if key not in seen_roots:
                seen_roots.add(key)
                dedup_roots.append(norm)
        removed_roots = [r for r in old_roots if os.path.normcase(af._norm_root(r)) not in seen_roots]
        self.app._roots = dedup_roots
        self.app._prune_removed_roots(removed_roots)
        def _enable_of(cdict):
            return {
                "filename": bool(cdict.get("_enable_filename", True)),
                "shape": bool(cdict.get("_enable_shape", True)),
                "qr": bool(cdict.get("qr", {}).get("enabled", True)),
                "ocr": bool(cdict.get("ocr", {}).get("enabled", True)),
            }

        old_sig = af.result_signature(self.cfg, _enable_of(self.cfg))
        old_phash = copy.deepcopy(self.cfg.get('phash', {}))
        self.cfg.clear()
        self.cfg.update(data)
        new_sig = af.result_signature(self.cfg, _enable_of(self.cfg))
        new_theme = data.get("ui_theme")
        if new_theme in ("light", "dark") and new_theme != self.app.theme:
            setTheme(Theme.DARK if new_theme == "dark" else Theme.LIGHT)
            self.app.theme = new_theme
        self.app.set_palette(data.get("ui_palette", CDST.DEFAULT_PALETTE), save=False)
        self.app.set_density(data.get("ui_density", CDST.DEFAULT_DENSITY), save=False)
        self._sync_similar_after_change(old_phash, data.get('phash', {}))
        if hasattr(self.app, "folder_bar"):
            self.app.folder_bar.rebuild()
            self.app.refresh()
            self.app._reload_reason_filter()
        if old_sig != new_sig and (self.app.items or self.app._scan_outcome is not None):
            self.app._toast("识别参数已更新，重新扫描后生效")
        else:
            self.app._toast("设置已保存")
        self.accept()
        return True


# ================================================================ 规则编辑（精简版）
class RuleEditorLite(WorkbenchDialog):
    """规则管理：文件名 / OCR 词库 / 白名单，Pivot 切换（currentItemChanged 驱动）。"""

    def __init__(self, parent, cfg_ref, *, score_high_override=None):
        super().__init__(parent)
        self.cfg = cfg_ref
        self._score_high_override = score_high_override
        self.show_errors = True
        self.resizable = True
        self.preferred_width = 960
        self.min_width = 720
        self.min_height = 500

        self.viewLayout.addWidget(SubtitleLabel("规则管理", self.widget))
        tip = CaptionLabel("双击单元格编辑；保存时校验正则与权重。规则变更后下次扫描自动全量重判。",
                           self.widget)
        tip.setWordWrap(True)
        self.viewLayout.addWidget(tip)

        self.pivot = Pivot(self.widget)
        self._pages = {
            "filename_rules": self._rule_page(cfg_ref.get("filename_rules", []), False, "文件名规则", "filename_rules"),
            "ocr_keywords": self._rule_page(cfg_ref.get("ocr_keywords", []), True, "OCR 词库", "ocr_keywords"),
            "whitelist_rules": self._rule_page(cfg_ref.get("whitelist_rules", []), False, "白名单", "whitelist_rules"),
            "tester": self._tester_page(),
        }
        for key, pg in self._pages.items():
            self.pivot.addItem(routeKey=key, text=pg["label"])
        from dialog_ui import navigation
        self.pivot.hide()  # 保留既有自动化与快捷切页接口
        body = navigation(self, [(pg['label'], pg['page']) for pg in self._pages.values()])
        self.stack = self.page_stack
        keys = list(self._pages)
        self._syncing_tab = False

        def _maybe_refresh_tester(k):
            if k == "tester" and hasattr(self, "t_name") and hasattr(self, "t_in"):
                if self.t_name.text().strip() or self.t_in.toPlainText().strip():
                    self._run_test()

        def _on_pivot_change(k):
            if self._syncing_tab:
                return
            self._syncing_tab = True
            try:
                self._commit_all_edits()
                self.stack.setCurrentWidget(self._pages[k]["page"])
                self.navigation.setCurrentRow(keys.index(k))
                _maybe_refresh_tester(k)
            finally:
                self._syncing_tab = False

        def _on_nav_change(row):
            if self._syncing_tab or not (0 <= row < len(keys)):
                return
            self._syncing_tab = True
            try:
                self._commit_all_edits()
                k = keys[row]
                self.stack.setCurrentWidget(self._pages[k]["page"])
                self.pivot.setCurrentItem(k)
                _maybe_refresh_tester(k)
            finally:
                self._syncing_tab = False

        self.pivot.currentItemChanged.connect(_on_pivot_change)
        self.navigation.currentRowChanged.connect(_on_nav_change)
        self.viewLayout.addWidget(body, 1)
        self._err_banner = QLabel('', self.widget)
        self._err_banner.setObjectName('ruleErrorBanner')
        self._err_banner.setWordWrap(True)
        self._err_banner.hide()
        self.viewLayout.addWidget(self._err_banner)

        self.yesButton.setText("保存规则")
        self.cancelButton.setText("关闭")
        from workbench_ui import style_dialog
        style_dialog(self)
        self.pivot.setCurrentItem(keys[0])

    def _commit_all_edits(self):
        for pg in self._pages.values():
            t = pg.get("table")
            if t is not None:
                self._commit_table_edits(t)

    def eventFilter(self, obj, event):
        if (event.type() == QEvent.KeyPress
                and obj is getattr(self, "t_in", None)
                and event.key() in (Qt.Key_Return, Qt.Key_Enter)
                and (event.modifiers() & Qt.ControlModifier)):
            self._run_test()
            return True
        if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Delete:
            if isinstance(obj, TableWidget) and obj.state() != QAbstractItemView.EditingState:
                rows = sorted({ix.row() for ix in obj.selectedIndexes()}, reverse=True)
                if not rows and obj.currentRow() >= 0:
                    rows = [obj.currentRow()]
                for r in rows:
                    obj.removeRow(r)
                if rows and hasattr(self, "_err_banner") and self._err_banner.isVisible():
                    self._err_banner.clear()
                    self._err_banner.hide()
                for pg in self._pages.values():
                    if pg.get("table") is obj and callable(pg.get("sync_del")):
                        pg["sync_del"]()
                return True
        return super().eventFilter(obj, event)

    def _rule_page(self, rules, with_weight, label, rule_key):
        from PySide6.QtWidgets import QHeaderView, QTableWidgetItem
        page = QWidget(self.widget)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 8, 0, 0)
        t = TableWidget(page)
        cols = ["规则（正则）", "标签"] + (["权重"] if with_weight else [])
        t.setColumnCount(len(cols))
        t.setHorizontalHeaderLabels(cols)
        t.verticalHeader().setVisible(False)
        t.setShowGrid(False)
        t.setWordWrap(False)
        t.setBorderVisible(True)
        t.setBorderRadius(8)
        t.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        t.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        t.setColumnWidth(1, 160)
        if with_weight:
            t.setColumnWidth(2, 76)
        t.verticalHeader().setDefaultSectionSize(34)
        t.setRowCount(len(rules))
        for r, rule in enumerate(rules):
            pat_txt = str(rule.get("pattern", ""))
            lab_txt = str(rule.get("label", ""))
            it_p = QTableWidgetItem(pat_txt)
            it_p.setToolTip(pat_txt)
            t.setItem(r, 0, it_p)
            it_l = QTableWidgetItem(lab_txt)
            it_l.setToolTip(lab_txt)
            t.setItem(r, 1, it_l)
            if with_weight:
                t.setItem(r, 2, QTableWidgetItem(str(rule.get("weight", 1))))
        t.itemChanged.connect(lambda item: item.setToolTip(item.text()) if item is not None else None)
        t.installEventFilter(self)
        lay.addWidget(t, 1)
        row = QHBoxLayout()
        row.setContentsMargins(0, 6, 0, 0)
        btn_add = TransparentPushButton(FIF.ADD, "新增规则", page)
        btn_add.clicked.connect(lambda: self._add_row(t, with_weight))
        row.addWidget(btn_add)
        btn_del = TransparentPushButton(FIF.DELETE, "删除选中行", page)
        def _sync_del_state():
            btn_del.setEnabled(bool(t.selectedIndexes()))
        def _delete_rows():
            self._commit_table_edits(t)
            rows = sorted({ix.row() for ix in t.selectedIndexes()}, reverse=True)
            for r in rows:
                t.removeRow(r)
            if rows and hasattr(self, "_err_banner") and self._err_banner.isVisible():
                self._err_banner.clear()
                self._err_banner.hide()
            _sync_del_state()
        btn_del.clicked.connect(_delete_rows)
        t.itemSelectionChanged.connect(_sync_del_state)
        t.currentCellChanged.connect(lambda *_a: _sync_del_state())
        def _clear_err_on_edit(*_a):
            if hasattr(self, "_err_banner") and self._err_banner.isVisible():
                self._err_banner.clear()
                self._err_banner.hide()
        t.itemChanged.connect(_clear_err_on_edit)
        _sync_del_state()
        row.addWidget(btn_del)
        btn_reset = TransparentPushButton(FIF.SYNC, "恢复默认", page)
        btn_reset.setToolTip(f"将{label}重置为软件预设（需点击「保存规则」才写入配置）")
        btn_reset.clicked.connect(lambda: (self._reset_rule_page(t, with_weight, label, rule_key), _sync_del_state()))
        row.addWidget(btn_reset)
        row.addStretch(1)
        lay.addLayout(row)
        t.setMinimumHeight(260)
        return {"page": page, "table": t, "weight": with_weight, "label": label,
                "btn_del": btn_del, "sync_del": _sync_del_state}

    def _reset_rule_page(self, t, with_weight, label, rule_key):
        from PySide6.QtWidgets import QTableWidgetItem
        parent = self.parentWidget()
        app_win = getattr(parent, "app", parent) if parent is not None else None
        if app_win is not None and hasattr(app_win, "_ask"):
            if not app_win._ask("恢复默认规则", f"将「{label}」恢复为默认预设？\n（点击「保存规则」后生效，关闭窗口可放弃）"):
                return
        self._commit_table_edits(t)
        defaults = af.DEFAULT_CONFIG.get(rule_key, [])
        t.setRowCount(len(defaults))
        for r, rule in enumerate(defaults):
            pat_txt = str(rule.get("pattern", ""))
            lab_txt = str(rule.get("label", ""))
            it_p = QTableWidgetItem(pat_txt)
            it_p.setToolTip(pat_txt)
            t.setItem(r, 0, it_p)
            it_l = QTableWidgetItem(lab_txt)
            it_l.setToolTip(lab_txt)
            t.setItem(r, 1, it_l)
            if with_weight:
                t.setItem(r, 2, QTableWidgetItem(str(rule.get("weight", 1))))
        if app_win is not None and hasattr(app_win, "_toast"):
            app_win._toast(f"已将「{label}」恢复为默认规则，点击保存后生效")
        if hasattr(self, "_err_banner"):
            self._err_banner.clear()
            self._err_banner.hide()

    @staticmethod
    def _commit_table_edits(t):
        if t is None:
            return
        from PySide6.QtWidgets import QAbstractItemDelegate, QLineEdit
        if t.state() == QAbstractItemView.EditingState:
            editor = t.focusWidget()
            if editor is None or editor is t or editor is t.viewport() or not t.isAncestorOf(editor):
                idx = t.currentIndex()
                editor = t.indexWidget(idx) if idx.isValid() else None
                if editor is None:
                    editors = t.viewport().findChildren(QLineEdit)
                    editor = editors[0] if editors else None
            if editor is not None and editor is not t and editor is not t.viewport() and t.isAncestorOf(editor):
                try:
                    t.commitData(editor)
                    t.closeEditor(editor, QAbstractItemDelegate.NoHint)
                except Exception:
                    pass

    def _collect_rules(self):
        """从三个表格实时收集规则（与保存校验完全一致，无效行记录位置与提示）。"""
        out = {}
        error_items = []
        for key, pg in self._pages.items():
            t = pg.get("table")
            if t is None:
                continue
            self._commit_table_edits(t)
            label = pg.get("label", key)
            rules = []
            for r in range(t.rowCount()):
                pat_it, lab_it = t.item(r, 0), t.item(r, 1)
                pat = (pat_it.text() if pat_it else "").strip()
                lab = (lab_it.text() if lab_it else "").strip()
                if not pat:
                    raw_w = ((t.item(r, 2).text() if t.item(r, 2) else "") or "").strip() if pg["weight"] else ""
                    if lab in ("", "自定义") and raw_w in ("", "1"):
                        continue
                    error_items.append((key, r, f"{label} 第{r + 1}行：规则（正则）不能为空"))
                    continue
                if len(pat) > 500:
                    error_items.append((key, r, f"{label} 第{r + 1}行：正则长度超过 500 字符限制"))
                    continue
                try:
                    re.compile(pat)
                except re.error:
                    error_items.append((key, r, f"{label} 第{r + 1}行：正则无效「{pat[:40]}」"))
                    continue
                rule = {"pattern": pat, "label": lab or "自定义"}
                if pg["weight"]:
                    w_it = t.item(r, 2)
                    raw_w = (w_it.text() if w_it else "1").strip() or "1"
                    try:
                        val = float(raw_w)
                        if not (1 <= val <= 10000 and val.is_integer()):
                            raise ValueError("weight out of range")
                        rule["weight"] = int(val)
                    except (ValueError, OverflowError):
                        error_items.append((key, r, f"{label} 第{r + 1}行：权重须为 1–10000 的整数"))
                        continue
                rules.append(rule)
            out[key] = rules
        return out, error_items

    def _tester_page(self):
        """规则测试器：贴 OCR 文本（可选文件名）试算得分与判定，用当前表格内容（不必先保存）。"""
        from PySide6.QtWidgets import QLineEdit
        page = QWidget(self.widget)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 8, 0, 0)
        lay.setSpacing(8)
        lay.addWidget(CaptionLabel("文件名（可选，测文件名规则 / 白名单）", page))
        self.t_name = QLineEdit(page)
        self.t_name.setPlaceholderText("例如：预览_@DemoChannel.jpg")
        self.t_name.returnPressed.connect(self._run_test)
        lay.addWidget(self.t_name)
        lay.addWidget(CaptionLabel("OCR 识别文本（把图上可能出现的文字贴进来）", page))
        self.t_in = TextEdit(page)
        self.t_in.setPlaceholderText("例如：免费发布 关注我的频道 t.me/demo 扫码进群（Ctrl+Enter 快速计算）")
        self.t_in.setMinimumHeight(110)
        self.t_in.installEventFilter(self)
        lay.addWidget(self.t_in)
        btn = PrimaryPushButton("计算得分", page)
        btn.clicked.connect(self._run_test)
        self._tester_btn = btn
        lay.addWidget(btn)
        self.t_out = TextEdit(page)
        self.t_out.setReadOnly(True)
        self.t_out.setMinimumHeight(150)
        lay.addWidget(self.t_out, 1)
        self.refresh_custom_theme()
        return {"page": page, "label": "规则测试器"}

    def refresh_custom_theme(self):
        d = isDarkTheme()
        if hasattr(self, '_err_banner'):
            fg_d, fill_d, edge_d = CDST.sem(d, "danger")
            self._err_banner.setStyleSheet(
                f"QLabel#ruleErrorBanner {{ background:{fill_d}; color:{fg_d};"
                f" border:1px solid {edge_d}; border-radius:{CDST.R_LG}px;"
                f" padding:7px 12px; font-size:12px; }}"
            )
        if not hasattr(self, '_tester_btn'):
            return
        d = isDarkTheme()
        accent = CDST.c(d, CDSTT.clay)
        accent_h = CDST.c(d, CDST.CLAY_HOVER)
        on_accent = CDST.c(d, CDSTT.text_on_clay)
        dis_fg = "rgba(255,255,255,0.32)" if d else "rgba(28,24,20,0.34)"
        btn_qss = (
            f"PrimaryPushButton {{ background:{accent};"
            f" color:{on_accent}; border:1px solid {accent}; border-radius:{CDST.R_LG}px; padding:5px 16px; font-weight:600; outline:none; }}"
            f"PrimaryPushButton:hover {{ background:{accent_h}; border-color:{accent_h}; }}"
            f"PrimaryPushButton:pressed {{ background:{accent}; border-color:{accent}; }}"
        )
        te_qss = (
            f"TextEdit {{ background:{CDST.c(d, CDSTT.glass_card)}; border:1px solid {CDST.c(d, CDSTT.border)};"
            f" border-radius:{CDST.R_LG}px; color:{CDST.c(d, CDSTT.text)}; }}"
        )
        setCustomStyleSheet(self._tester_btn, btn_qss, btn_qss)
        GE.set_primary_button_icon_colors(self._tester_btn, on_accent, dis_fg)
        setCustomStyleSheet(self.t_in, te_qss, te_qss)
        setCustomStyleSheet(self.t_out, te_qss, te_qss)

    def _run_test(self):
        rules, error_items = self._collect_rules()
        warnings = [msg for _, _, msg in error_items]
        text = self.t_in.toPlainText()
        raw_name = self.t_name.text().strip()
        name = Path(raw_name).name if raw_name else ""
        ocr_cfg = self.cfg.get("ocr", {})
        high = float(self._score_high_override if self._score_high_override is not None else ocr_cfg.get("score_high", 6))
        lines = []
        if warnings:
            lines.append(f"[提示] 表格中存在 {len(warnings)} 条无效规则（已跳过，保存时需修正）：")
            lines += [f"  · {w}" for w in warnings[:5]]
            lines.append("")

        wl_hits = af.match_rules(name, rules.get("whitelist_rules", [])) if name else []
        fn_hits = af.match_rules(name, rules.get("filename_rules", [])) if name else []
        hits, score, _ = af.score_ocr_texts([text], rules.get("ocr_keywords", [])) if text.strip() else ([], 0.0, "")

        if wl_hits:
            vtext = "正常（白名单放行）"
        elif fn_hits:
            vtext = "广告（文件名规则命中）"
        elif score >= high:
            vtext = f"广告（{score:g} ≥ 阈值 {high:g}）"
        elif hits:
            vtext = f"疑似（词库命中，{score:g} 未达到广告阈值 {high:g}）"
        else:
            vtext = "正常（词库未命中）"

        lines.append(f"判定：{vtext}")
        lines.append(f"OCR 得分：{score:g}（广告 ≥{high:g}；低于广告阈值的词库命中记疑似）")
        if wl_hits:
            lines.append("\n白名单命中：")
            lines += [f"  · {h['label']}（{h['detail']}）" for h in wl_hits]
        if fn_hits:
            lines.append("\n文件名规则命中：")
            lines += [f"  · {h['label']}（{h['detail']}）" for h in fn_hits]
        if hits:
            lines.append("\nOCR 词库命中：")
            lines += [f"  · {h['label']}" for h in hits]
        elif text.strip():
            lines.append("\nOCR 词库未命中任何规则")
        if not name and not text.strip():
            lines.append("（请输入文件名或 OCR 文本）")
        self.t_out.setPlainText("\n".join(lines))

    def _add_row(self, t, with_weight):
        self._commit_table_edits(t)
        r = t.rowCount()
        t.setRowCount(r + 1)
        from PySide6.QtWidgets import QTableWidgetItem
        first_item = QTableWidgetItem("")
        t.setItem(r, 0, first_item)
        t.setItem(r, 1, QTableWidgetItem("自定义"))
        if with_weight:
            t.setItem(r, 2, QTableWidgetItem("1"))
        t.scrollToItem(first_item)
        t.setCurrentCell(r, 0)
        t.editItem(first_item)
        for pg in self._pages.values():
            if pg.get("table") is t and callable(pg.get("sync_del")):
                pg["sync_del"]()

    def validate(self):
        return self.do_save()

    def do_save(self):
        new_rules, error_items = self._collect_rules()
        if error_items:
            err_key, err_row, _ = error_items[0]
            self.pivot.setCurrentItem(err_key)
            err_table = self._pages[err_key].get("table")
            if err_table is not None and 0 <= err_row < err_table.rowCount():
                err_table.selectRow(err_row)
                item0 = err_table.item(err_row, 0)
                if item0 is not None:
                    err_table.scrollToItem(item0)
            if self.show_errors:
                summary = "；".join(msg for _, _, msg in error_items[:3])
                if len(error_items) > 3:
                    summary += f"（另有 {len(error_items) - 3} 条）"
                if hasattr(self, '_err_banner'):
                    self._err_banner.setText("无法保存：" + summary)
                    self._err_banner.show()
                self.show_toast("无法保存：" + summary, 'err')
            return False
        if hasattr(self, '_err_banner'):
            self._err_banner.clear()
            self._err_banner.hide()
        candidate = copy.deepcopy(self.cfg)
        for key, rules in new_rules.items():
            candidate[key] = rules
        try:
            af.save_config(candidate)
        except OSError as exc:
            if self.show_errors:
                if hasattr(self, '_err_banner'):
                    self._err_banner.setText(f'无法保存：{exc}')
                    self._err_banner.show()
                self.show_toast(f'无法保存：{exc}', 'err')
            else:
                parent = self.parentWidget()
                app_win = getattr(parent, "app", parent) if parent is not None else None
                if app_win is not None and hasattr(app_win, "_info"):
                    app_win._info("无法保存", str(exc))
            return False
        for key, rules in new_rules.items():
            self.cfg[key] = rules
        parent = self.parentWidget()
        app_win = getattr(parent, "app", parent) if parent is not None else None
        if app_win is not None and hasattr(app_win, "_toast"):
            app_win._toast("规则已写入配置，下次扫描生效")
        self.accept()
        return True


# ================================================================ 广告扫描记录
class HistoryDialog(WorkbenchDialog):
    """广告扫描记录中心：批次记录（左表右详）+ 已扫描文件夹台账（去重聚合与快捷操作）。"""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.resizable = True
        self.preferred_width = 1060
        self.preferred_height = 680
        self.min_width = 760
        self.min_height = 520
        self.viewLayout.setContentsMargins(20, 14, 20, 12)
        self.viewLayout.setSpacing(10)
        self.viewLayout.addWidget(SubtitleLabel("广告扫描记录", self.widget))
        tip = CaptionLabel("查看最近 300 次扫描批次、历史文件夹完整路径、识别通道与命中明细，支持一键加入扫描或送去画质对比。", self.widget)
        tip.setWordWrap(True)
        self.viewLayout.addWidget(tip)

        from PySide6.QtWidgets import QHeaderView, QScrollArea, QSplitter, QTableWidgetItem
        from dialog_ui import _GlassCardFrame
        from compare_ui import _CompareViewTabs
        self._QTI = QTableWidgetItem

        hist = list(reversed(af.load_history()))
        self._hist_all = hist
        self._folder_rows = af.aggregate_history_folders(list(reversed(hist)))

        # ---- 顶部 4 张 KPI 玻璃卡 ----
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(10)
        self._kpi_labels = {}
        for key, label in (
            ("scans", "累计扫描次数"),
            ("folders", "历史扫描目录"),
            ("images", "累计扫描图片"),
            ("hits", "累计检出广告/疑似"),
        ):
            card = _GlassCardFrame(self, radius=11.0)
            cl = QVBoxLayout(card)
            cl.setContentsMargins(14, 8, 14, 9)
            cl.setSpacing(2)
            hl = QLabel(label, card)
            hl.setObjectName("mutedText")
            vl = QLabel("0", card)
            vl.setStyleSheet("font-size:18px;font-weight:700;")
            cl.addWidget(hl)
            cl.addWidget(vl)
            self._kpi_labels[key] = (hl, vl)
            kpi_row.addWidget(card, 1)
        self.viewLayout.addLayout(kpi_row)

        # ---- 双视图切换条 ----
        self.view_tabs = _CompareViewTabs(
            ["扫描批次记录", f"已扫描文件夹台账 ({len(self._folder_rows)})"],
            self._switch_view,
            self,
        )
        self.viewLayout.addWidget(self.view_tabs, 0, Qt.AlignLeft)
        self.view_stack = QStackedWidget(self)

        # ==================== 页面 1：扫描批次记录 ====================
        p_runs = QWidget(self)
        pr_lay = QVBoxLayout(p_runs)
        pr_lay.setContentsMargins(0, 4, 0, 0)
        pr_lay.setSpacing(8)
        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        self.search = SearchLineEdit(p_runs)
        self.search.setPlaceholderText('搜索时间、文件夹名或完整路径')
        top_row.addWidget(self.search, 1)
        self.cb_hit_filter = ComboBox(p_runs)
        self.cb_hit_filter.addItems(['全部记录', '仅看有命中', '仅看零命中'])
        self.cb_hit_filter.setFixedHeight(32)
        self.cb_hit_filter.setMinimumWidth(116)
        self.cb_hit_filter.currentIndexChanged.connect(lambda _=0: self._filter(self.search.text()))
        top_row.addWidget(self.cb_hit_filter)
        self.btn_refresh_hist = PushButton(FIF.SYNC, '刷新', p_runs)
        self.btn_refresh_hist.setFixedHeight(32)
        self.btn_refresh_hist.setToolTip('重新加载最新扫描记录（F5）')
        self.btn_refresh_hist.clicked.connect(self.reload_history)
        top_row.addWidget(self.btn_refresh_hist)
        self.btn_export_hist = PushButton('导出 CSV', p_runs)
        self.btn_export_hist.setFixedHeight(32)
        self.btn_export_hist.clicked.connect(self._export_history_csv)
        top_row.addWidget(self.btn_export_hist)
        self.btn_del_history = PushButton('删除选中', p_runs)
        self.btn_del_history.setFixedHeight(32)
        self.btn_del_history.setEnabled(False)
        self.btn_del_history.clicked.connect(self._delete_selected)
        top_row.addWidget(self.btn_del_history)
        self.btn_clear_history = PushButton('清空历史', p_runs)
        self.btn_clear_history.setFixedHeight(32)
        self.btn_clear_history.clicked.connect(self._clear_history)
        top_row.addWidget(self.btn_clear_history)
        pr_lay.addLayout(top_row)

        summary = CaptionLabel('', p_runs)
        self._summary_lbl = summary
        pr_lay.addWidget(summary)

        splitter = QSplitter(Qt.Horizontal, p_runs)
        splitter.setChildrenCollapsible(False)
        t = TableWidget(splitter)
        t.setColumnCount(5)
        t.setHorizontalHeaderLabels(["时间", "文件夹", "总数", "命中(广/疑/异)", "耗时"])
        t.verticalHeader().setVisible(False)
        t.setShowGrid(False)
        t.setBorderVisible(True)
        t.setBorderRadius(8)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.ExtendedSelection)
        t.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        t.setWordWrap(False)
        t.setColumnWidth(0, 166)
        t.setColumnWidth(2, 66)
        t.setColumnWidth(3, 140)
        t.setColumnWidth(4, 72)
        t.setMinimumHeight(260)
        t.cellDoubleClicked.connect(lambda row, _col: self._copy_row_summary(row))
        t.itemSelectionChanged.connect(self._on_run_selection_changed)
        t.setContextMenuPolicy(Qt.CustomContextMenu)
        t.customContextMenuRequested.connect(self._on_context_menu)
        t.installEventFilter(self)
        self.table = t
        splitter.addWidget(t)

        # 右侧详情抽屉
        self._detail_card = _GlassCardFrame(splitter, radius=11.0)
        dc_lay = QVBoxLayout(self._detail_card)
        dc_lay.setContentsMargins(14, 12, 14, 12)
        dc_lay.setSpacing(6)
        self._det_title = QLabel("选择左侧扫描批次查看详情", self._detail_card)
        self._det_title.setStyleSheet("font-size:13px;font-weight:700;")
        dc_lay.addWidget(self._det_title)
        self._det_scroll = QScrollArea(self._detail_card)
        self._det_scroll.setWidgetResizable(True)
        self._det_scroll.setFrameShape(QScrollArea.NoFrame)
        self._det_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._det_body = QWidget(self._det_scroll)
        self._det_body_lay = QVBoxLayout(self._det_body)
        self._det_body_lay.setContentsMargins(0, 0, 4, 0)
        self._det_body_lay.setSpacing(8)
        self._det_scroll.setWidget(self._det_body)
        dc_lay.addWidget(self._det_scroll, 1)
        self._detail_card.setMinimumWidth(240)
        splitter.addWidget(self._detail_card)
        splitter.setSizes([640, 310])
        pr_lay.addWidget(splitter, 1)

        self._empty_hist_lbl = CaptionLabel("还没有扫描记录，跑一次扫描后这里会出现历史。", p_runs)
        self._empty_hist_lbl.setVisible(not hist)
        pr_lay.addWidget(self._empty_hist_lbl)
        self.view_stack.addWidget(p_runs)

        # ==================== 页面 2：已扫描文件夹台账 ====================
        p_folders = QWidget(self)
        pf_lay = QVBoxLayout(p_folders)
        pf_lay.setContentsMargins(0, 4, 0, 0)
        pf_lay.setSpacing(8)
        f_top = QHBoxLayout()
        f_top.setSpacing(8)
        self.folder_search = SearchLineEdit(p_folders)
        self.folder_search.setPlaceholderText('搜索已扫描的文件夹名称或完整路径')
        self.folder_search.textChanged.connect(self._filter_folders)
        f_top.addWidget(self.folder_search, 1)
        self.btn_fld_open = PushButton(FIF.FOLDER, '打开目录', p_folders)
        self.btn_fld_open.setFixedHeight(32)
        self.btn_fld_open.clicked.connect(self._open_selected_ledger_dir)
        self.btn_fld_add = PushButton(FIF.FOLDER_ADD, '加入扫描', p_folders)
        self.btn_fld_add.setFixedHeight(32)
        self.btn_fld_add.clicked.connect(self._add_selected_ledger_to_scan)
        self.btn_fld_compare = PrimaryPushButton(FIF.PHOTO, '送去画质对比', p_folders)
        self.btn_fld_compare.setFixedHeight(32)
        self.btn_fld_compare.clicked.connect(self._send_ledger_to_compare)
        self.btn_fld_filter = PushButton('查看该目录历史', p_folders)
        self.btn_fld_filter.setFixedHeight(32)
        self.btn_fld_filter.clicked.connect(self._filter_runs_by_ledger)
        for b in (self.btn_fld_open, self.btn_fld_add, self.btn_fld_filter, self.btn_fld_compare):
            f_top.addWidget(b)
        pf_lay.addLayout(f_top)

        ft = TableWidget(p_folders)
        ft.setColumnCount(7)
        ft.setHorizontalHeaderLabels(["文件夹", "完整路径", "状态", "次数", "最近扫描", "最近图数", "最近命中"])
        ft.verticalHeader().setVisible(False)
        ft.setShowGrid(False)
        ft.setBorderVisible(True)
        ft.setBorderRadius(8)
        ft.setEditTriggers(QAbstractItemView.NoEditTriggers)
        ft.setSelectionBehavior(QAbstractItemView.SelectRows)
        ft.setSelectionMode(QAbstractItemView.ExtendedSelection)
        ft.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        ft.setWordWrap(False)
        ft.setColumnWidth(0, 150)
        ft.setColumnWidth(2, 74)
        ft.setColumnWidth(3, 56)
        ft.setColumnWidth(4, 158)
        ft.setColumnWidth(5, 76)
        ft.setColumnWidth(6, 76)
        ft.itemSelectionChanged.connect(self._sync_ledger_buttons)
        ft.cellDoubleClicked.connect(lambda _r, _c: self._open_selected_ledger_dir())
        ft.setContextMenuPolicy(Qt.CustomContextMenu)
        ft.customContextMenuRequested.connect(self._on_folder_context_menu)
        ft.installEventFilter(self)
        self.folder_table = ft
        pf_lay.addWidget(ft, 1)
        self._empty_folder_lbl = CaptionLabel("没有匹配的扫描文件夹。", p_folders)
        self._empty_folder_lbl.hide()
        pf_lay.addWidget(self._empty_folder_lbl)
        pf_hint = CaptionLabel("提示：按住 Ctrl/Shift 可多选 2 个及以上仍存在的文件夹，直接点击「送去画质对比」。", p_folders)
        pf_lay.addWidget(pf_hint)
        self.view_stack.addWidget(p_folders)

        self.viewLayout.addWidget(self.view_stack, 1)
        self.search.textChanged.connect(self._filter)
        self.search.searchSignal.connect(self._filter)

        self.yesButton.setVisible(False)
        self.cancelButton.setText("关闭")
        from workbench_ui import style_dialog
        style_dialog(self)
        self._reload_tables()
        self.refresh_custom_theme()

    def reload_history(self):
        self._hist_all = list(reversed(af.load_history()))
        self._reload_tables()

    def _switch_view(self, index: int):
        self.view_stack.setCurrentIndex(index)
        if index == 1:
            self._sync_ledger_buttons()

    def _reload_tables(self):
        hist = self._hist_all
        self._folder_rows = af.aggregate_history_folders(list(reversed(hist)))
        self.view_tabs.set_label(1, f"已扫描文件夹台账 ({len(self._folder_rows)})")

        # KPI 统计
        total_scanned = sum(
            h.get("total", 0) for h in hist
            if isinstance(h.get("total"), (int, float)) and not isinstance(h.get("total"), bool)
        )
        total_hits = sum(
            h.get("hits", 0) for h in hist
            if isinstance(h.get("hits"), (int, float)) and not isinstance(h.get("hits"), bool)
        )
        self._kpi_labels["scans"][1].setText(f"{len(hist)} 次")
        self._kpi_labels["folders"][1].setText(f"{len(self._folder_rows)} 个")
        self._kpi_labels["images"][1].setText(f"{int(total_scanned):,} 张")
        self._kpi_labels["hits"][1].setText(f"{int(total_hits):,} 张")
        self._paint_kpi_colors()
        self.btn_clear_history.setEnabled(bool(hist))
        self.btn_export_hist.setEnabled(bool(hist))

        t = self.table
        t.setUpdatesEnabled(False)
        t.blockSignals(True)
        try:
            t.clearSelection()
            t.setRowCount(len(hist))
            for r, h in enumerate(hist):
                t.setItem(r, 0, self._QTI(str(h.get("time", ""))))
                roots_val = h.get("roots", [])
                roots_text = "、".join(map(str, roots_val)) if isinstance(roots_val, list) else str(roots_val or "")
                root_paths = h.get("root_paths", [])
                tip_text = "\n".join(map(str, root_paths)) if isinstance(root_paths, list) and root_paths else roots_text
                roots_item = self._QTI(roots_text)
                roots_item.setToolTip(tip_text)
                t.setItem(r, 1, roots_item)
                t.setItem(r, 2, self._QTI(str(h.get("total", 0))))
                t.setItem(r, 3, self._QTI(
                    f"{h.get('hits', 0)}（{h.get('ad', 0)} / {h.get('suspect', 0)} / {h.get('error', 0)}）"))
                dur = h.get("duration", 0)
                is_num_dur = isinstance(dur, (int, float)) and not isinstance(dur, bool)
                t.setItem(r, 4, self._QTI(f"{dur:.1f}s" if is_num_dur else str(dur)))
        finally:
            t.blockSignals(False)
            t.setUpdatesEnabled(True)

        dark_t = isDarkTheme()
        ft = self.folder_table
        ft.setUpdatesEnabled(False)
        ft.blockSignals(True)
        try:
            ft.clearSelection()
            ft.setRowCount(len(self._folder_rows))
            for r, frow in enumerate(self._folder_rows):
                status_txt = "存在" if frow["exists"] else ("早期记录" if not frow["has_full_path"] else "已移除")
                path_txt = frow["path"] if frow["has_full_path"] else "（早期版本未记录完整路径）"
                it_name = self._QTI(frow["name"])
                it_name.setToolTip(path_txt)
                ft.setItem(r, 0, it_name)
                it_path = self._QTI(path_txt)
                it_path.setToolTip(path_txt)
                ft.setItem(r, 1, it_path)
                it_st = self._QTI(status_txt)
                st_col = CDST.c(dark_t, CDSTT.ok if frow["exists"] else (CDSTT.text_3 if not frow["has_full_path"] else CDSTT.danger))
                it_st.setForeground(GE.parse_color(st_col))
                ft.setItem(r, 2, it_st)
                ft.setItem(r, 3, self._QTI(str(frow["scan_count"])))
                ft.setItem(r, 4, self._QTI(frow["last_time"]))
                ft.setItem(r, 5, self._QTI(str(frow["last_total"])))
                ft.setItem(r, 6, self._QTI(str(frow["last_hits"])))
                ft.setRowHeight(r, 34)
        finally:
            ft.blockSignals(False)
            ft.setUpdatesEnabled(True)

        self._filter(self.search.text())
        if hasattr(self, "folder_search"):
            self._filter_folders(self.folder_search.text())
        if hist:
            first_vis = next((r for r in range(t.rowCount()) if not t.isRowHidden(r)), -1)
            if first_vis >= 0:
                t.selectRow(first_vis)
        else:
            self._render_run_detail(-1)
        self._sync_ledger_buttons()

    def _selected_run_rows(self) -> list[int]:
        rows = sorted({ix.row() for ix in self.table.selectedIndexes() if not self.table.isRowHidden(ix.row())})
        return [r for r in rows if 0 <= r < len(self._hist_all)]

    def _on_run_selection_changed(self):
        rows = self._selected_run_rows()
        has = bool(rows)
        self.btn_del_history.setEnabled(has)
        self.btn_del_history.setText(f'删除选中 ({len(rows)})' if len(rows) > 1 else '删除选中')
        cur = self.table.currentRow()
        show_row = cur if cur in rows else (rows[0] if rows else -1)
        self._render_run_detail(show_row)

    def _render_run_detail(self, row: int):
        while self._det_body_lay.count():
            it = self._det_body_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        if not (0 <= row < len(self._hist_all)):
            self._det_title.setText("选择左侧扫描批次查看详情")
            hint_lbl = CaptionLabel("可查看完整文件夹路径、各目录统计、识别通道、处置回写及命中样本。", self._det_body)
            hint_lbl.setWordWrap(True)
            hint_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            self._det_body_lay.addWidget(hint_lbl)
            self._det_body_lay.addStretch(1)
            return
        h = self._hist_all[row]
        dark = isDarkTheme()
        sel_n = len(self._selected_run_rows())
        prefix = f"[已选 {sel_n} 条] " if sel_n > 1 else ""
        self._det_title.setText(f"{prefix}{h.get('time', '未知时间')} · 共 {h.get('total', 0)} 张")

        # 识别方式与缓存/处置汇总
        en = h.get("enable")
        if isinstance(en, dict):
            labels = [("文件名", en.get("filename")), ("形状", en.get("shape")),
                      ("二维码", en.get("qr")), ("OCR", en.get("ocr"))]
            ch_txt = " · ".join(f"{name}" for name, on in labels if on) or "未记录"
        else:
            ch_txt = "早期记录未保存识别通道"
        disp = h.get("disposed") if isinstance(h.get("disposed"), dict) else {}
        disp_parts = []
        if disp.get("quarantine"):
            disp_parts.append(f"隔离 {disp['quarantine']}")
        if disp.get("recycle"):
            disp_parts.append(f"回收站 {disp['recycle']}")
        if disp.get("delete"):
            disp_parts.append(f"删除 {disp['delete']}")
        disp_txt = "，".join(disp_parts) if disp_parts else "未在本轮直接处置"
        cached_n = int(h.get("cached", 0) or 0)
        meta_lbl = QLabel(
            f"识别通道：{ch_txt}\n缓存命中：{cached_n} 张   |   处置记录：{disp_txt}",
            self._det_body,
        )
        meta_lbl.setWordWrap(True)
        meta_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        meta_lbl.setStyleSheet(
            f"background:{CDST.c(dark, CDSTT.seg_track)};border:1px solid {CDST.c(dark, CDSTT.border_soft)};"
            f"border-radius:8px;padding:8px 10px;font-size:11px;color:{CDST.c(dark, CDSTT.text_2)};"
        )
        self._det_body_lay.addWidget(meta_lbl)

        # 文件夹明细
        f_head = QLabel("扫描文件夹明细", self._det_body)
        f_head.setStyleSheet("font-size:12px;font-weight:600;margin-top:4px;")
        self._det_body_lay.addWidget(f_head)

        fstats = h.get("folder_stats")
        if isinstance(fstats, list) and fstats:
            for fs in fstats:
                self._det_body_lay.addWidget(self._build_folder_detail_chip(fs, dark))
        else:
            r_paths = h.get("root_paths") if isinstance(h.get("root_paths"), list) else []
            r_names = h.get("roots") if isinstance(h.get("roots"), list) else []
            if r_paths:
                for i, rp in enumerate(r_paths):
                    self._det_body_lay.addWidget(self._build_folder_detail_chip({
                        "path": rp, "name": r_names[i] if i < len(r_names) else Path(rp).name, "total": None,
                    }, dark))
            else:
                legacy_lbl = CaptionLabel(
                    f"早期记录仅保存目录名：{'、'.join(map(str, r_names)) or '无'}", self._det_body
                )
                legacy_lbl.setWordWrap(True)
                legacy_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
                self._det_body_lay.addWidget(legacy_lbl)

        # 命中广告明细样本
        samples = h.get("hit_samples")
        if isinstance(samples, list) and samples:
            s_head = QLabel(f"命中明细（已存 {len(samples)} 条）", self._det_body)
            s_head.setStyleSheet("font-size:12px;font-weight:600;margin-top:6px;")
            self._det_body_lay.addWidget(s_head)
            avail_w = max(200, (self._det_scroll.viewport().width() if hasattr(self, "_det_scroll") else 320) - 24)
            for smp in samples[:40]:
                sp = str(smp.get("path", ""))
                sv = VERDICT_TEXT.get(smp.get("verdict", ""), smp.get("verdict", ""))
                sr = str(smp.get("reason", ""))
                raw_txt = f"[{sv}] {Path(sp).name}  ·  {sr}"
                line_btn = QPushButton(self._det_body)
                line_btn.setCursor(Qt.PointingHandCursor)
                line_btn.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
                fm_smp = QFontMetrics(line_btn.font())
                line_btn.setText(fm_smp.elidedText(raw_txt, Qt.ElideRight, avail_w))
                line_btn.setToolTip(f"{sp}\n{sr}")
                line_btn.setStyleSheet(
                    f"QPushButton {{ text-align:left;background:transparent;border:none;"
                    f" color:{CDST.c(dark, CDSTT.text_2)};font-size:11px;padding:3px 4px;border-radius:4px; }}"
                    f"QPushButton:hover {{ background:{CDST.c(dark, CDSTT.hover)};color:{CDST.c(dark, CDSTT.text)}; }}"
                )
                def _open_sample(_=False, p_str=sp):
                    p = Path(p_str)
                    if p.exists() and os.name == 'nt':
                        norm_p = os.path.normpath(str(p))
                        if not any(ch in norm_p for ch in ('"', '\n', '\r')):
                            subprocess.Popen(f'explorer.exe /select,"{norm_p}"')
                            return
                    if p.parent.exists():
                        QDesktopServices.openUrl(QUrl.fromLocalFile(str(p.parent)))
                    else:
                        self.show_toast("文件及所在目录均已不存在", "warn")
                line_btn.clicked.connect(_open_sample)
                self._det_body_lay.addWidget(line_btn)
        self._det_body_lay.addStretch(1)

    def _build_folder_detail_chip(self, fs: dict, dark: bool) -> QWidget:
        box = QFrame(self._det_body)
        box.setObjectName("histFolderChip")
        box.setStyleSheet(
            f"QFrame#histFolderChip {{ background:{CDST.c(dark, CDSTT.seg_track)};"
            f" border:1px solid {CDST.c(dark, CDSTT.border_soft)}; border-radius:8px; }}"
        )
        vl = QVBoxLayout(box)
        vl.setContentsMargins(9, 7, 9, 7)
        vl.setSpacing(4)
        fp = str(fs.get("path", ""))
        exists = bool(fp and Path(fp).is_dir())
        name_txt = str(fs.get("name", "") or Path(fp).name or fp)
        title = QLabel(f"{name_txt}" + ("" if exists else "（已移除）"), box)
        title.setWordWrap(True)
        title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        title.setStyleSheet(f"font-size:12px;font-weight:600;border:none;background:transparent;color:{CDST.c(dark, CDSTT.text if exists else CDSTT.text_3)};")
        vl.addWidget(title)
        path_lbl = QLabel(fp, box)
        path_lbl.setWordWrap(True)
        path_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        path_lbl.setStyleSheet(f"font-size:10px;border:none;background:transparent;color:{CDST.c(dark, CDSTT.text_3)};")
        vl.addWidget(path_lbl)
        if fs.get("total") is not None:
            stat_lbl = QLabel(
                f"共 {fs.get('total', 0)} 张 · 广 {fs.get('ad', 0)} / 疑 {fs.get('suspect', 0)} / 异 {fs.get('error', 0)}",
                box,
            )
            stat_lbl.setStyleSheet(f"font-size:11px;border:none;background:transparent;color:{CDST.c(dark, CDSTT.text_2)};")
            vl.addWidget(stat_lbl)
        btns = QHBoxLayout()
        btns.setSpacing(6)
        sec_bg = "rgba(255,255,255,0.06)" if dark else "rgba(255,255,255,0.90)"
        sec_hov = CDST.c(dark, CDSTT.hover)
        bdr = CDST.c(dark, CDSTT.border)
        bdr_s = CDST.c(dark, CDSTT.border_strong)
        txt_c = CDST.c(dark, CDSTT.text)
        dis_bg = "rgba(255,255,255,0.05)" if dark else "rgba(28,24,20,0.05)"
        dis_fg = "rgba(255,255,255,0.32)" if dark else "rgba(28,24,20,0.34)"
        chip_btn_qss = (
            f"PushButton {{ background:{sec_bg}; color:{txt_c}; border:1px solid {bdr};"
            f" border-radius:6px; padding:0 10px; font-size:12px; font-weight:500; outline:none; }}"
            f"PushButton:hover {{ background:{sec_hov}; border-color:{bdr_s}; }}"
            f"PushButton:disabled {{ background:{dis_bg}; color:{dis_fg}; border-color:{bdr}; }}"
        )
        b_open = PushButton("打开目录", box)
        b_open.setFixedHeight(24)
        b_open.setEnabled(exists)
        setCustomStyleSheet(b_open, chip_btn_qss, chip_btn_qss)
        def _open_chip_dir(_=False, p_str=fp):
            if p_str and Path(p_str).is_dir():
                QDesktopServices.openUrl(QUrl.fromLocalFile(p_str))
            else:
                self.show_toast("该文件夹已不存在或已被移除", "warn")
        b_open.clicked.connect(_open_chip_dir)
        b_add = PushButton("加入扫描", box)
        b_add.setFixedHeight(24)
        busy = self.app._scan_running() or self.app._disposing or self.app._file_busy
        b_add.setEnabled(exists and not busy)
        setCustomStyleSheet(b_add, chip_btn_qss, chip_btn_qss)
        def _add_chip_dir(_=False, p_str=fp):
            if p_str and Path(p_str).is_dir():
                self.app.add_folders([p_str])
            else:
                self.show_toast("该文件夹已不存在或已被移除", "warn")
        b_add.clicked.connect(_add_chip_dir)
        btns.addWidget(b_open)
        btns.addWidget(b_add)
        btns.addStretch(1)
        vl.addLayout(btns)
        return box

    def _copy_row_summary(self, row: int):
        if not (0 <= row < len(self._hist_all)):
            return
        h = self._hist_all[row]
        roots_val = h.get("roots", [])
        roots_text = "、".join(map(str, roots_val)) if isinstance(roots_val, list) else str(roots_val or "")
        line = (f"{h.get('time', '')} | 目录：{roots_text} | 总数：{h.get('total', 0)} | "
                f"命中：{h.get('hits', 0)}（广 {h.get('ad', 0)} / 疑 {h.get('suspect', 0)} / 异 {h.get('error', 0)}）")
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(line)
        self.app._toast('已复制扫描摘要')

    def eventFilter(self, obj, event):
        if event.type() == QEvent.KeyPress:
            if event.key() == Qt.Key_F5 and obj in (getattr(self, 'table', None), getattr(self, 'folder_table', None)):
                self.reload_history()
                return True
            if obj in (getattr(self, 'table', None), getattr(self, 'folder_table', None)) and event.matches(QKeySequence.SelectAll):
                # 仅全选可见行，防止清空搜索后意外操作隐藏记录
                t = obj
                sm = t.selectionModel()
                model = t.model()
                if sm is not None and model is not None:
                    sel = QItemSelection()
                    for r in range(t.rowCount()):
                        if not t.isRowHidden(r):
                            sel.select(model.index(r, 0), model.index(r, t.columnCount() - 1))
                    t.blockSignals(True)
                    try:
                        sm.select(sel, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
                    finally:
                        t.blockSignals(False)
                if obj is self.table:
                    self._on_run_selection_changed()
                else:
                    self._sync_ledger_buttons()
                return True
            if obj is getattr(self, 'table', None):
                if event.matches(QKeySequence.Copy):
                    row = self.table.currentRow()
                    if 0 <= row < len(self._hist_all) and not self.table.isRowHidden(row):
                        self._copy_row_summary(row)
                        return True
                if event.key() == Qt.Key_Delete and self._selected_run_rows():
                    self._delete_selected()
                    return True
            if obj is getattr(self, 'folder_table', None):
                if event.key() in (Qt.Key_Return, Qt.Key_Enter) and event.modifiers() in (Qt.NoModifier, Qt.KeypadModifier):
                    self._open_selected_ledger_dir()
                    return True
        return super().eventFilter(obj, event)

    def _on_folder_context_menu(self, pos):
        row = self.folder_table.rowAt(pos.y())
        if not (0 <= row < len(self._folder_rows)) or self.folder_table.isRowHidden(row):
            return
        if not any(ix.row() == row for ix in self.folder_table.selectedIndexes()):
            self.folder_table.selectRow(row)
        picked = self._selected_ledger_rows()
        existing = [r for r in picked if r["exists"] and r["has_full_path"]]
        busy = self.app._scan_running() or self.app._disposing or self.app._file_busy
        menu = GE.create_glass_menu(self, isDarkTheme(), menu_cls=QMenu)
        a_open = menu.addAction("打开目录", self._open_selected_ledger_dir)
        a_open.setEnabled(bool(existing))
        a_add = menu.addAction("加入扫描", self._add_selected_ledger_to_scan)
        a_add.setEnabled(bool(existing) and not busy)
        a_cmp = menu.addAction("送去画质对比", self._send_ledger_to_compare)
        a_cmp.setEnabled(len(existing) >= 2 and not busy)
        menu.addSeparator()
        a_flt = menu.addAction("查看该目录扫描历史", self._filter_runs_by_ledger)
        a_flt.setEnabled(len(picked) == 1)
        menu.exec(self.folder_table.viewport().mapToGlobal(pos))

    def _on_context_menu(self, pos):
        row = self.table.rowAt(pos.y())
        if not (0 <= row < len(self._hist_all)) or self.table.isRowHidden(row):
            return
        if row not in self._selected_run_rows():
            self.table.selectRow(row)
        sel_rows = self._selected_run_rows()
        menu = GE.create_glass_menu(self, isDarkTheme(), menu_cls=QMenu)
        menu.addAction('复制扫描摘要', lambda: self._copy_row_summary(row))
        del_label = f'删除选中的 {len(sel_rows)} 条记录' if len(sel_rows) > 1 else '删除此条记录'
        menu.addAction(del_label, self._delete_selected)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _filter(self, text):
        query = text.strip().casefold()
        hit_mode = self.cb_hit_filter.currentIndex() if hasattr(self, "cb_hit_filter") else 0
        shown = 0
        matched_scanned = 0
        t = self.table
        sm = t.selectionModel()
        model = t.model()
        deselect_sel = QItemSelection()
        t.setUpdatesEnabled(False)
        t.blockSignals(True)
        try:
            for row in range(t.rowCount()):
                h = self._hist_all[row] if row < len(self._hist_all) else {}
                r_paths = h.get("root_paths", [])
                hay = " ".join([
                    t.item(row, 0).text() if t.item(row, 0) else "",
                    t.item(row, 1).text() if t.item(row, 1) else "",
                    " ".join(map(str, r_paths)) if isinstance(r_paths, list) else "",
                ]).casefold()
                match_q = (not query) or (query in hay)
                hits_n = int(h.get("hits", 0) or 0) if isinstance(h.get("hits", 0), (int, float)) else 0
                match_h = (hit_mode == 0) or (hit_mode == 1 and hits_n > 0) or (hit_mode == 2 and hits_n == 0)
                match = match_q and match_h
                t.setRowHidden(row, not match)
                if not match and sm is not None and model is not None:
                    deselect_sel.select(model.index(row, 0), model.index(row, t.columnCount() - 1))
                if match:
                    shown += 1
                    val = h.get("total", 0)
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        matched_scanned += val
            if sm is not None and not deselect_sel.isEmpty():
                sm.select(deselect_sel, QItemSelectionModel.Deselect | QItemSelectionModel.Rows)
        finally:
            t.blockSignals(False)
            t.setUpdatesEnabled(True)
        total_cnt = len(self._hist_all)
        total_scanned = sum(
            h.get("total", 0) for h in self._hist_all
            if isinstance(h.get("total"), (int, float)) and not isinstance(h.get("total"), bool)
        )
        if query or hit_mode != 0:
            self._summary_lbl.setText(
                f'匹配 {shown} / 共 {total_cnt} 次扫描   ·   匹配扫描 {int(matched_scanned):,} 张 / 累计 {int(total_scanned):,} 张图片'
            )
        else:
            self._summary_lbl.setText(f'共 {total_cnt} 次扫描   ·   累计扫描 {int(total_scanned):,} 张图片')
        if not self._hist_all:
            self._empty_hist_lbl.setText("还没有扫描记录，跑一次扫描后这里会出现历史。")
            self._empty_hist_lbl.setVisible(True)
        elif shown == 0:
            self._empty_hist_lbl.setText("没有匹配的扫描记录。")
            self._empty_hist_lbl.setVisible(True)
        else:
            self._empty_hist_lbl.setVisible(False)
        self._on_run_selection_changed()

    def _filter_folders(self, text: str):
        query = text.strip().casefold()
        shown = 0
        ft = self.folder_table
        sm = ft.selectionModel()
        model = ft.model()
        deselect_sel = QItemSelection()
        ft.setUpdatesEnabled(False)
        ft.blockSignals(True)
        try:
            for row in range(ft.rowCount()):
                hay = " ".join(
                    ft.item(row, c).text() if ft.item(row, c) else ""
                    for c in (0, 1)
                ).casefold()
                match = not (query and query not in hay)
                ft.setRowHidden(row, not match)
                if not match and sm is not None and model is not None:
                    deselect_sel.select(model.index(row, 0), model.index(row, ft.columnCount() - 1))
                elif match:
                    shown += 1
            if sm is not None and not deselect_sel.isEmpty():
                sm.select(deselect_sel, QItemSelectionModel.Deselect | QItemSelectionModel.Rows)
        finally:
            ft.blockSignals(False)
            ft.setUpdatesEnabled(True)
        if hasattr(self, "_empty_folder_lbl"):
            if not self._folder_rows:
                self._empty_folder_lbl.setText("还没有已扫描的文件夹记录。")
                self._empty_folder_lbl.setVisible(True)
            elif shown == 0:
                self._empty_folder_lbl.setText("没有匹配的扫描文件夹。")
                self._empty_folder_lbl.setVisible(True)
            else:
                self._empty_folder_lbl.setVisible(False)
        self._sync_ledger_buttons()

    def _selected_ledger_rows(self) -> list[dict]:
        rows = sorted({ix.row() for ix in self.folder_table.selectedIndexes() if not self.folder_table.isRowHidden(ix.row())})
        return [self._folder_rows[r] for r in rows if 0 <= r < len(self._folder_rows)]

    def _sync_ledger_buttons(self):
        picked = self._selected_ledger_rows()
        existing = [r for r in picked if r["exists"] and r["has_full_path"]]
        busy = self.app._scan_running() or self.app._disposing or self.app._file_busy
        self.btn_fld_open.setEnabled(bool(existing))
        self.btn_fld_add.setEnabled(bool(existing) and not busy)
        self.btn_fld_compare.setEnabled(len(existing) >= 2 and not busy)
        self.btn_fld_filter.setEnabled(len(picked) == 1)

    def _open_selected_ledger_dir(self):
        picked = [r for r in self._selected_ledger_rows() if r["has_full_path"]]
        if not picked:
            return
        p = Path(picked[0]["path"])
        if p.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))
        else:
            self.show_toast("该文件夹已不存在或已被移除", "warn")

    def _add_selected_ledger_to_scan(self):
        picked = [r["path"] for r in self._selected_ledger_rows() if r["has_full_path"] and Path(r["path"]).is_dir()]
        if picked:
            self.app.add_folders(picked)
        else:
            self.show_toast("所选文件夹已不存在", "warn")

    def _send_ledger_to_compare(self):
        picked = [r["path"] for r in self._selected_ledger_rows() if r["has_full_path"] and Path(r["path"]).is_dir()]
        if len(picked) < 2:
            self.show_toast("请至少选中 2 个仍存在的历史文件夹", "warn")
            return
        self.accept()
        QTimer.singleShot(0, lambda dirs=picked: self.app.open_folder_compare(initial_dirs=dirs))

    def _filter_runs_by_ledger(self):
        picked = self._selected_ledger_rows()
        if len(picked) != 1:
            return
        target = picked[0]["path"] if picked[0]["has_full_path"] else picked[0]["name"]
        self.view_tabs.set_index(0)
        if hasattr(self, "cb_hit_filter"):
            self.cb_hit_filter.blockSignals(True)
            self.cb_hit_filter.setCurrentIndex(0)
            self.cb_hit_filter.blockSignals(False)
        self.search.blockSignals(True)
        self.search.setText(target)
        self.search.blockSignals(False)
        self._filter(target)

    def _delete_selected(self):
        rows = self._selected_run_rows()
        if not rows:
            return
        recs = [self._hist_all[r] for r in rows]
        if len(recs) == 1:
            msg = f"确定删除 {recs[0].get('time', '')} 的这条扫描记录？\n（不影响缓存或隔离区文件）"
        else:
            msg = f"确定删除选中的 {len(recs)} 条扫描记录？\n（不影响缓存或隔离区文件）"
        if not self.app._ask('删除记录', msg):
            return
        ids_to_del = [str(rec.get("id")) for rec in recs if rec.get("id")]
        legacy_keys = {
            (str(rec.get("time", "")), rec.get("total", 0), rec.get("hits", 0), tuple(rec.get("roots", []) if isinstance(rec.get("roots"), list) else []))
            for rec in recs if not rec.get("id")
        }
        if ids_to_del:
            af.delete_history_records(ids_to_del)
        if legacy_keys:
            # 对无 id 早期记录按内容特征安全匹配删除，避免并发新增时下标错位
            with af._HISTORY_LOCK:
                cur_hist = af.load_history()
                kept = []
                for h in cur_hist:
                    if isinstance(h, dict) and not h.get("id"):
                        k = (str(h.get("time", "")), h.get("total", 0), h.get("hits", 0), tuple(h.get("roots", []) if isinstance(h.get("roots"), list) else []))
                        if k in legacy_keys:
                            legacy_keys.discard(k)
                            continue
                    kept.append(h)
                af._write_json_atomic(af.HISTORY_PATH, kept)
        self._hist_all = list(reversed(af.load_history()))
        self._reload_tables()
        self.show_toast(f'已删除 {len(recs)} 条扫描记录', 'ok')

    def _export_history_csv(self):
        visible_recs = [
            self._hist_all[r] for r in range(self.table.rowCount())
            if not self.table.isRowHidden(r) and r < len(self._hist_all)
        ]
        if not visible_recs:
            self.show_toast("当前筛选条件下没有可导出的记录", "warn")
            return
        default = f"广告扫描记录_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        out_path, _ = QFileDialog.getSaveFileName(self, "导出扫描记录", default, "CSV 文件 (*.csv)")
        if not out_path:
            return
        import csv
        def _c(val):
            s = str(val).replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
            return ("'" + s) if s.lstrip(" \t").startswith(("=", "+", "-", "@")) else s
        try:
            with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["时间", "文件夹", "完整路径", "总数", "缓存命中", "命中", "广告", "疑似", "异常", "耗时(s)", "处置数"])
                for h in visible_recs:
                    roots_s = "、".join(map(str, h.get("roots", []))) if isinstance(h.get("roots"), list) else str(h.get("roots", ""))
                    paths_s = "; ".join(map(str, h.get("root_paths", []))) if isinstance(h.get("root_paths"), list) else ""
                    disp = h.get("disposed") if isinstance(h.get("disposed"), dict) else {}
                    disp_sum = sum(int(disp.get(k, 0) or 0) for k in ("quarantine", "recycle", "delete"))
                    w.writerow([
                        _c(h.get("time", "")), _c(roots_s), _c(paths_s),
                        h.get("total", 0), h.get("cached", 0), h.get("hits", 0),
                        h.get("ad", 0), h.get("suspect", 0), h.get("error", 0),
                        h.get("duration", 0), disp_sum,
                    ])
            self.show_toast(f"已导出 {len(visible_recs)} 条记录：{Path(out_path).name}", "ok")
        except OSError as exc:
            self.app._info("导出失败", str(exc))

    def _clear_history(self):
        if not self._hist_all:
            return
        if not self.app._ask('清空历史', '将清空全部扫描历史记录（不影响已缓存的扫描结果与隔离区文件）。确定继续？'):
            return
        try:
            af.save_history([])
        except Exception as exc:
            self.app._info('清空失败', str(exc))
            return
        self._hist_all = []
        self.search.clear()
        if hasattr(self, "folder_search"):
            self.folder_search.clear()
        self._reload_tables()
        self.app._toast('扫描历史已清空')

    def _paint_kpi_colors(self):
        dark = isDarkTheme()
        kpis = getattr(self, "_kpi_labels", {})
        if not kpis:
            return
        total_hits = sum(
            h.get("hits", 0) for h in self._hist_all
            if isinstance(h.get("hits"), (int, float)) and not isinstance(h.get("hits"), bool)
        )
        color_map = {
            "scans": CDST.c(dark, CDSTT.clay),
            "folders": CDST.c(dark, CDSTT.info),
            "images": CDST.c(dark, CDSTT.text),
            "hits": CDST.c(dark, CDSTT.danger if total_hits > 0 else CDSTT.ok),
        }
        for key, (_, vl) in kpis.items():
            vl.setStyleSheet(f"font-size:18px;font-weight:700;color:{color_map.get(key, CDST.c(dark, CDSTT.text))};background:transparent;")

    def refresh_custom_theme(self):
        dark = isDarkTheme()
        txt = CDST.c(dark, CDSTT.text)
        if hasattr(self, "view_tabs"):
            self.view_tabs.refresh_theme()
        self._paint_kpi_colors()
        if hasattr(self, "folder_table"):
            for r, frow in enumerate(getattr(self, "_folder_rows", ())):
                cell = self.folder_table.item(r, 2)
                if cell is not None:
                    st_col = CDST.c(dark, CDSTT.ok if frow["exists"] else (CDSTT.text_3 if not frow["has_full_path"] else CDSTT.danger))
                    cell.setForeground(GE.parse_color(st_col))
        if hasattr(self, "_det_title"):
            self._det_title.setStyleSheet(f"font-size:13px;font-weight:700;color:{txt};background:transparent;")
        if hasattr(self, "_det_scroll"):
            self._det_scroll.setStyleSheet("QScrollArea { background:transparent; border:none; }")
            self._det_scroll.viewport().setStyleSheet("background:transparent;")
        if hasattr(self, "table"):
            sel_rows = self._selected_run_rows()
            cur = self.table.currentRow()
            show_row = cur if cur in sel_rows else (sel_rows[0] if sel_rows else -1)
            self._render_run_detail(show_row)


# ================================================================ 隔离区管理
class QuarantineDialog(WorkbenchDialog):
    """隔离区条目管理：查看 / 还原选中 / 彻底删除选中 / 全部还原。"""

    def __init__(self, app, q_root: Path):
        super().__init__(app)
        self.app = app
        self.q_root = q_root
        self.resizable = True
        self.preferred_width = 960
        self.min_width = 720
        self.min_height = 500
        self.viewLayout.addWidget(SubtitleLabel("隔离区管理", self.widget))
        self.lbl_path = CaptionLabel(str(q_root), self.widget)
        self.lbl_path.setWordWrap(True)
        self.viewLayout.addWidget(self.lbl_path)

        pathrow = QHBoxLayout()
        self.locations = ComboBox(self)
        known = []
        seen_locs = set()
        for loc in [str(q_root)] + list(app.cfg.get('quarantine_locations', [])):
            if not loc:
                continue
            norm_loc = af._norm_root(loc)
            key = os.path.normcase(norm_loc)
            if key not in seen_locs:
                seen_locs.add(key)
                known.append(norm_loc)
        self.locations.addItems(known)
        self.locations.setMinimumWidth(200)
        self.locations.currentTextChanged.connect(self._switch_location)
        self.btn_browse = PushButton('打开其他隔离区…', self)
        self.btn_browse.setMinimumWidth(152)
        self.btn_browse.setFixedHeight(32)
        self.btn_browse.clicked.connect(self._browse_location)
        pathrow.addWidget(self.locations, 1)
        pathrow.addWidget(self.btn_browse)
        self.viewLayout.addLayout(pathrow)
        self.search = SearchLineEdit(self)
        self.search.setPlaceholderText('搜索文件名或原位置')
        self.search.textChanged.connect(self._filter)
        self.search.searchSignal.connect(self._filter)
        self.viewLayout.addWidget(self.search)
        self.selection_info = CaptionLabel('请选择需要还原或删除的文件', self)
        self.viewLayout.addWidget(self.selection_info)

        from PySide6.QtWidgets import QHeaderView, QTableWidgetItem
        self._QTI = QTableWidgetItem
        t = TableWidget(self.widget)
        t.setColumnCount(4)
        t.setHorizontalHeaderLabels(["文件", "原位置", "隔离时间", "状态"])
        t.verticalHeader().setVisible(False)
        t.setShowGrid(False)
        t.setBorderVisible(True)
        t.setBorderRadius(8)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        t.setWordWrap(False)
        t.setColumnWidth(0, 160)
        t.setColumnWidth(2, 160)
        t.setColumnWidth(3, 110)
        t.setMinimumHeight(260)
        self.table = t
        t.itemSelectionChanged.connect(self._selection_changed)
        t.cellDoubleClicked.connect(lambda row, _col: self._open_entry_file(row))
        t.setContextMenuPolicy(Qt.CustomContextMenu)
        t.customContextMenuRequested.connect(self._on_context_menu)
        t.installEventFilter(self)
        self.viewLayout.addWidget(t)
        self._empty_q_lbl = CaptionLabel('', self.widget)
        self._empty_q_lbl.hide()
        self.viewLayout.addWidget(self._empty_q_lbl)

        row = QHBoxLayout()
        self.btn_rs = TransparentPushButton(FIF.BACK_TO_WINDOW, "还原选中", self.widget)
        self.btn_rs.clicked.connect(self._restore_selected)
        self.btn_dl = TransparentPushButton(FIF.DELETE, "彻底删除选中", self.widget)
        self.btn_dl.clicked.connect(self._delete_selected)
        self.btn_ra = TransparentPushButton("全部还原", self.widget)
        self.btn_ra.clicked.connect(self._restore_all)
        self.btn_clean_missing = TransparentPushButton("清理失效记录", self.widget)
        self.btn_clean_missing.setToolTip("一键移除清单中文件已丢失的失效条目")
        self.btn_clean_missing.setEnabled(False)
        self.btn_clean_missing.clicked.connect(self._clean_missing)
        self.btn_open_dir = TransparentPushButton(FIF.FOLDER, "打开目录", self.widget)
        self.btn_open_dir.clicked.connect(self._open_current_location)
        self.btn_rf = TransparentPushButton(FIF.SYNC, "刷新", self.widget)
        self.btn_rf.clicked.connect(self.reload)
        for b in (self.btn_rs, self.btn_dl, self.btn_ra, self.btn_clean_missing, self.btn_open_dir, self.btn_rf):
            row.addWidget(b)
        row.addStretch(1)
        self.viewLayout.addLayout(row)

        self.yesButton.setVisible(False)
        self.cancelButton.setText("关闭")
        from workbench_ui import style_dialog
        style_dialog(self)
        self.reload()

    def _open_entry_file(self, row: int):
        if self.app._file_busy:
            return
        if not (0 <= row < len(self.entries)):
            return
        entry = self.entries[row]
        dst = Path(entry.get("dst", ""))
        if not dst.exists():
            self.app._toast('隔离文件已丢失，无法预览', ok=False)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(dst)))

    def _reveal_entry_file(self, row: int):
        if self.app._file_busy:
            return
        if not (0 <= row < len(self.entries)):
            return
        dst = Path(self.entries[row].get("dst", ""))
        if not dst.exists():
            if dst.parent.exists():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(dst.parent)))
            else:
                self.app._toast('隔离文件及所在目录均已不存在', ok=False)
            return
        try:
            if os.name == 'nt':
                norm_p = os.path.normpath(str(dst))
                if not any(ch in norm_p for ch in ('"', '\n', '\r')):
                    subprocess.Popen(f'explorer.exe /select,"{norm_p}"')
                    return
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(dst.parent)))
        except Exception:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(dst.parent)))

    def _on_context_menu(self, pos):
        if self.app._file_busy:
            return
        row = self.table.rowAt(pos.y())
        if not (0 <= row < len(self.entries)) or self.table.isRowHidden(row):
            return
        if not any(ix.row() == row for ix in self.table.selectedIndexes()):
            self.table.selectRow(row)
        entry = self.entries[row]
        busy = self.app._file_busy
        menu = GE.create_glass_menu(self, isDarkTheme(), menu_cls=QMenu)
        act_open = menu.addAction('打开图片预览', lambda: self._open_entry_file(row))
        act_open.setEnabled(not busy and bool(entry.get('exists', False)))
        act_rev = menu.addAction('在资源管理器中定位', lambda: self._reveal_entry_file(row))
        act_rev.setEnabled(not busy)
        menu.addSeparator()
        act_rs = menu.addAction('还原选中', self._restore_selected)
        act_dl = menu.addAction('彻底删除选中', self._delete_selected)
        act_rs.setEnabled(not busy and bool(self._selected_dsts()))
        act_dl.setEnabled(not busy and bool(self._selected_dsts()))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def eventFilter(self, obj, event):
        if obj is getattr(self, 'table', None) and event.type() == QEvent.KeyPress:
            if event.matches(QKeySequence.SelectAll):
                # 批量构造可见行选区，防止大表下 O(N^2) 信号风暴
                t = self.table
                sm = t.selectionModel()
                model = t.model()
                if sm is not None and model is not None:
                    sel = QItemSelection()
                    for r in range(t.rowCount()):
                        if not t.isRowHidden(r):
                            sel.select(model.index(r, 0), model.index(r, t.columnCount() - 1))
                    t.blockSignals(True)
                    try:
                        sm.select(sel, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
                    finally:
                        t.blockSignals(False)
                self._selection_changed()
                return True
            if event.key() == Qt.Key_Delete and not self.app._file_busy:
                if self._selected_dsts():
                    self._delete_selected()
                return True
            if event.key() == Qt.Key_F5 and not self.app._file_busy:
                self.reload()
                return True
            if (event.key() in (Qt.Key_Return, Qt.Key_Enter)
                    and event.modifiers() in (Qt.NoModifier, Qt.KeypadModifier)):
                row = self.table.currentRow()
                if 0 <= row < len(self.entries) and not self.table.isRowHidden(row):
                    self._open_entry_file(row)
                    return True
        return super().eventFilter(obj, event)

    def _open_current_location(self):
        if self.q_root.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.q_root)))
        else:
            self.app._toast('当前隔离目录不存在', ok=False)

    def _switch_location(self, directory):
        if directory and not self.app._file_busy:
            self.q_root = Path(directory)
            if hasattr(self, 'search'):
                self.search.blockSignals(True)
                self.search.clear()
                self.search.blockSignals(False)
            self.reload()

    def _browse_location(self):
        if self.app._file_busy:
            return
        directory = QFileDialog.getExistingDirectory(self, '打开已有隔离区（含 manifest.json）', str(self.q_root))
        if directory:
            resolved = Path(directory).resolve()
            if not (resolved / 'manifest.json').exists() and not (resolved / '.ad-filter-journal.jsonl').exists():
                self.app._info('无法打开隔离区', '所选目录中没有隔离清单或恢复日志。')
                return
            normalized = str(resolved)
            norm_key = os.path.normcase(normalized)
            known = list(self.app.cfg.get('quarantine_locations', []))
            if not any(os.path.normcase(af._norm_root(p)) == norm_key for p in known if p):
                known.append(normalized)
                self.app.cfg['quarantine_locations'] = known
                try:
                    af.save_config(self.app.cfg)
                except Exception:
                    pass
            existing_idx = next((i for i in range(self.locations.count())
                                 if os.path.normcase(af._norm_root(self.locations.itemText(i))) == norm_key), -1)
            if existing_idx < 0:
                self.locations.addItem(normalized)
                existing_idx = self.locations.count() - 1
            if self.locations.currentIndex() == existing_idx:
                self.q_root = resolved
                if hasattr(self, 'search'):
                    self.search.blockSignals(True)
                    self.search.clear()
                    self.search.blockSignals(False)
                self.reload()
            else:
                self.locations.setCurrentIndex(existing_idx)

    def reject(self):
        if self.app._file_busy:
            self.app._toast('请等待当前隔离区操作完成', ok=False)
            return
        super().reject()

    def closeEvent(self, event):
        if self.app._file_busy:
            self.app._toast('请等待当前隔离区操作完成', ok=False)
            event.ignore()
            return
        super().closeEvent(event)

    def _filter(self, text=None):
        query = (self.search.text() if text is None else text).strip().casefold()
        t = self.table
        sm = t.selectionModel()
        model = t.model()
        deselect_sel = QItemSelection()
        t.setUpdatesEnabled(False)
        t.blockSignals(True)
        try:
            for row in range(t.rowCount()):
                match = any(
                    query in (t.item(row, col).text() if t.item(row, col) else '').casefold()
                    for col in (0, 1)
                )
                t.setRowHidden(row, not match)
                if not match and sm is not None and model is not None:
                    deselect_sel.select(model.index(row, 0), model.index(row, t.columnCount() - 1))
            if sm is not None and not deselect_sel.isEmpty():
                sm.select(deselect_sel, QItemSelectionModel.Deselect | QItemSelectionModel.Rows)
        finally:
            t.blockSignals(False)
            t.setUpdatesEnabled(True)
        self._selection_changed()

    def _selection_changed(self):
        count = len({i.row() for i in self.table.selectedIndexes() if not self.table.isRowHidden(i.row())})
        total = self.table.rowCount()
        query = self.search.text().strip() if hasattr(self, 'search') else ''
        if query:
            shown = sum(1 for r in range(total) if not self.table.isRowHidden(r))
            self.selection_info.setText(f'匹配 {shown} / 共 {total} 项   ·   已选 {count} 项')
        else:
            self.selection_info.setText(f'共 {total} 项   ·   已选 {count} 项')
        busy = self.app._file_busy
        self.btn_rs.setEnabled(bool(count) and not busy)
        self.btn_dl.setEnabled(bool(count) and not busy)
        self.btn_ra.setEnabled(bool(total) and not busy)
        self.btn_ra.setText(f'全部还原 ({total})' if query and total else '全部还原')
        if hasattr(self, 'btn_clean_missing'):
            missing_n = sum(1 for e in getattr(self, 'entries', []) if not e.get('exists', True))
            self.btn_clean_missing.setEnabled(missing_n > 0 and not busy)
            self.btn_clean_missing.setText(f'清理失效 ({missing_n})' if missing_n else '清理失效记录')
        if hasattr(self, '_empty_q_lbl'):
            if total == 0:
                self._empty_q_lbl.setText('当前隔离区暂无记录。')
                self._empty_q_lbl.setVisible(True)
            elif query and sum(1 for r in range(total) if not self.table.isRowHidden(r)) == 0:
                self._empty_q_lbl.setText('没有匹配的隔离记录。')
                self._empty_q_lbl.setVisible(True)
            else:
                self._empty_q_lbl.setVisible(False)

    def reload(self):
        try:
            self.entries = af.list_quarantine(self.q_root)
        except (OSError, ValueError, KeyError) as error:
            self.entries = []
            self.app._info('无法读取隔离区', str(error))
        t = self.table
        dark_q = isDarkTheme()
        ok_col = GE.parse_color(CDST.c(dark_q, CDSTT.ok))
        err_col = GE.parse_color(CDST.c(dark_q, CDSTT.danger))
        t.setUpdatesEnabled(False)
        t.blockSignals(True)
        try:
            t.clearSelection()
            t.setCurrentCell(-1, -1)
            t.setRowCount(len(self.entries))
            for r, e in enumerate(self.entries):
                dst = e.get("dst", "")
                src_txt = e.get("src", "")
                it0 = self._QTI(Path(dst).name)
                it0.setData(Qt.UserRole, dst)
                it0.setToolTip(dst)
                t.setItem(r, 0, it0)
                it1 = self._QTI(src_txt)
                it1.setToolTip(src_txt)
                t.setItem(r, 1, it1)
                t.setItem(r, 2, self._QTI(e.get("time", "")))
                exists = bool(e.get("exists"))
                it_st = self._QTI("已隔离" if exists else "文件丢失")
                it_st.setForeground(ok_col if exists else err_col)
                t.setItem(r, 3, it_st)
        finally:
            t.blockSignals(False)
            t.setUpdatesEnabled(True)
        self.lbl_path.setText(f"{self.q_root}   ·   {len(self.entries)} 项")
        for b in (self.locations, self.btn_browse, self.btn_rf, self.btn_open_dir, self.search,
                  self.cancelButton, getattr(self, 'closeButton', None)):
            if b is not None:
                b.setEnabled(not self.app._file_busy)
        self._filter()

    def _selected_entries(self):
        rows = {i.row() for i in self.table.selectedIndexes() if not self.table.isRowHidden(i.row())}
        return [self.entries[r] for r in sorted(rows) if r < len(self.entries)]

    def _selected_dsts(self):
        return [e["dst"] for e in self._selected_entries()]

    def _run(self, fn, dsts, verb):
        if not dsts or self.app._file_busy or self.app._disposing:
            return
        self.app._file_busy = True
        self.app._sync_actions()
        self.selection_info.setText(f'正在{verb} {len(dsts)} 项，请稍候…')
        for b in (self.btn_rs, self.btn_dl, self.btn_ra, getattr(self, 'btn_clean_missing', None),
                  self.btn_open_dir, self.locations, self.btn_browse, self.btn_rf, self.search,
                  self.cancelButton, getattr(self, 'closeButton', None)):
            if b is not None:
                b.setEnabled(False)
        q_root = self.q_root
        dst_set = set(dsts)
        affected_srcs = [e["src"] for e in self.entries if e.get("dst") in dst_set and e.get("src")]

        def work():
            try:
                n, errors = fn(q_root, dsts, af.log_jsonl)
            except Exception as e:
                n, errors = 0, [str(e)]
            self.app.scan_q.put(("quarantine_op", (verb, n, errors, affected_srcs)))

        th = threading.Thread(target=work, daemon=True)
        self.app._quarantine_thread = th
        th.start()

    def _restore_selected(self):
        picked = self._selected_entries()
        if not picked:
            return
        present = [e["dst"] for e in picked if e.get("exists", True)]
        missing_cnt = len(picked) - len(present)
        if not present:
            self.app._info('无法还原', '所选记录的隔离文件均已丢失，可点击「清理失效记录」一键清理。')
            return
        if missing_cnt:
            if not self.app._ask("还原选中", f"将还原 {len(present)} 个存在的文件（自动跳过 {missing_cnt} 个已丢失记录）\n继续？"):
                return
        self._run(af.restore_quarantine_items, present, "还原")

    def _delete_selected(self):
        dsts = self._selected_dsts()
        if not dsts:
            return
        if not self.app._ask("彻底删除", f"将永久删除隔离区中 {len(dsts)} 个文件，不可恢复！\n继续？"):
            return
        self._run(af.delete_quarantine_items, dsts, "删除")

    def _restore_all(self):
        if not self.entries:
            return
        present = [e["dst"] for e in self.entries if e.get("exists", True)]
        missing_cnt = len(self.entries) - len(present)
        if not present:
            self.app._info('无法还原', '当前隔离区中的文件均已丢失，可点击「清理失效记录」一键清理。')
            return
        hidden_cnt = sum(1 for r in range(self.table.rowCount()) if self.table.isRowHidden(r))
        notes = []
        if hidden_cnt:
            notes.append(f'其中包含搜索隐藏的 {hidden_cnt} 项')
        if missing_cnt:
            notes.append(f'将自动跳过 {missing_cnt} 个已丢失记录')
        extra = f'（{"，".join(notes)}）' if notes else ''
        if not self.app._ask("全部还原", f"将把当前隔离区的 {len(present)} 个文件全部还原回原位置{extra}\n继续？"):
            return
        self._run(af.restore_quarantine_items, present, "还原")

    def _clean_missing(self):
        missing = [e["dst"] for e in self.entries if not e.get("exists", True)]
        if not missing:
            return
        if not self.app._ask("清理失效记录", f"将从清单中移除 {len(missing)} 条隔离文件已丢失的失效记录\n（不会影响磁盘上的任何现存文件）。继续？"):
            return
        self._run(af.delete_quarantine_items, missing, "清理")

    def refresh_custom_theme(self):
        dark_q = isDarkTheme()
        t = getattr(self, "table", None)
        if t is not None:
            for r, e in enumerate(getattr(self, "entries", ())):
                cell = t.item(r, 3)
                if cell is not None:
                    exists = bool(e.get("exists"))
                    cell.setForeground(GE.parse_color(CDST.c(dark_q, CDSTT.ok if exists else CDSTT.danger)))


# ================================================================ 入口
_RGBA_RE = re.compile(
    r"^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)"
    r"(?:\s*,\s*([\d.]+))?\s*\)$"
)


@lru_cache(maxsize=256)
def _parse_rgba(s: str) -> tuple[int, int, int, int]:
    m = _RGBA_RE.match(s)
    if m:
        r, g, b = (int(float(m.group(i))) for i in (1, 2, 3))
        a = m.group(4)
        if a is None:
            return (r, g, b, 255)
        af_ = float(a)
        alpha = int(round(af_ * 255)) if af_ <= 1.0 else int(af_)
        return (r, g, b, max(0, min(255, alpha)))
    c = QColor(s)
    return c.getRgb() if c.isValid() else (0, 0, 0, 0)


def _qc(css) -> "QColor":
    """CSS 颜色串 → QColor。**QPainter 自绘必须用它，不能直接 QColor(str)**：
    QColor 只认 #RRGGBB / 整数 alpha，不认 CSS 的 rgba(r,g,b,0.06) 浮点语法，
    解析失败会得到无效色，QPainter 按黑色画——"浅色主题下选中卡变黑"的真正根因
    （选中态要叠一层 clay_fill = rgba(...,0.06)，于是整卡被刷黑）。"""
    return QColor(*_parse_rgba(str(css).strip()))


_ICON_IMAGE = None


def app_icon_pixmap(size: int = 64, dpr: float = 0.0) -> "QPixmap":
    """应用图标：委托 icon_embed 抗锯齿圆角渲染并缓存，支持高 DPI 物理像素输出。"""
    import icon_embed
    if dpr <= 0:
        scr = QApplication.primaryScreen() if QApplication.instance() else None
        dpr = float(scr.devicePixelRatio()) if scr is not None else 1.0
    return icon_embed.get_app_pixmap(size=size, dpr=dpr)


def run_gui(return_app=False):
    qapp = QApplication.instance() or QApplication(sys.argv)
    qapp.setApplicationVersion(af.APP_VERSION)
    cfg = af.load_config()
    CDST.set_palette(cfg.get("ui_palette", CDST.DEFAULT_PALETTE))
    setThemeColor(CDST.c(cfg.get("ui_theme") == "dark", CDSTT.clay))
    import icon_embed
    qapp.setWindowIcon(icon_embed.get_app_icon())   # 多尺寸高清任务栏/系统窗口图标
    app = App(cfg)
    app._cache = af.Cache(af.CACHE_PATH)
    app._cache.check_config_version(cfg)
    if return_app:
        return app
    app.show()
    exit_code = 0
    try:
        exit_code = qapp.exec()
    finally:
        try:
            app.cancel.set()
            if hasattr(app, "_sim_cancel"):
                app._sim_cancel.set()
            for attr, t_out in (("scan_thread", 3.0), ("_sim_thread", 1.5), ("_dispose_thread", 3.0), ("_quarantine_thread", 3.0)):
                th = getattr(app, attr, None)
                if th is not None and th.is_alive():
                    th.join(timeout=t_out)
        except Exception:
            pass
        try:
            app._cache.commit()
            app._cache.close()
        except Exception:
            pass
    sys.exit(exit_code)   # 主事件循环——缺了它窗口一闪而过（exe 闪退根因）


# ================================================================ GUI 功能自测（v6 网格）
def gui_func_test() -> int:
    """GUI 功能自测：真窗口 + 临时目录，不碰真实数据。"""
    import shutil
    import tempfile

    results: list = []

    def check(name, cond, detail=""):
        results.append((name, bool(cond)))
        print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not cond else ""),
              flush=True)

    tmp = Path(tempfile.mkdtemp(prefix="adfilter_guitest_"))
    _c, _cf, _l, _h = af.CACHE_PATH, af.CONFIG_PATH, af.LOG_PATH, af.HISTORY_PATH
    app = None
    try:
        af.CACHE_PATH = tmp / "cache.db"
        af.CONFIG_PATH = tmp / "cfg.json"
        af.LOG_PATH = tmp / "log.jsonl"
        af.HISTORY_PATH = tmp / "hist.json"
        af.CONFIG_PATH.write_text(json.dumps({"ui_theme": "dark", "workers": 2}), encoding="utf-8")

        src_dir = af.APP_DIR / "testdata"
        if not (src_dir / "type1_拼图引流.jpg").exists():
            src_dir = tmp / "fixtures"
            af.make_fixtures(src_dir)
        scan_dir = tmp / "photos"
        (scan_dir / "sub").mkdir(parents=True)
        for nm in ("type1_拼图引流.jpg", "type2_长条贴图.png", "normal_01.jpg"):
            shutil.copy(src_dir / nm, scan_dir / nm)
        # 相似组样本：type2 副本
        from PIL import Image as _Im
        with _Im.open(scan_dir / "type2_长条贴图.png") as _src_im:
            _src_im.convert("RGB").save(scan_dir / "sub" / "copy_type2.png")

        qapp = QApplication.instance() or QApplication([])
        app = run_gui(return_app=True)
        app._quarantine_override = tmp / 'quarantine'
        app._ask = lambda title, content: True
        app._info = lambda title, content: None
        app._toast = lambda content, ok=True: None
        app.show()

        def pump(seconds=0.0, until=None, timeout=120):
            t0 = time.time()
            while time.time() - t0 < timeout:
                qapp.processEvents()
                if until and until():
                    return True
                if seconds > 0 and time.time() - t0 >= seconds:
                    return False
                time.sleep(0.02)
            return False

        # 从主窗口打开实际弹窗，校验打包资源读取及可见文案。
        about_text = []

        def inspect_about():
            dialog = qapp.activeModalWidget()
            if isinstance(dialog, AboutDialog):
                if dialog.version_label.isVisible() and dialog.check_button.isVisible():
                    about_text.append(dialog.version_label.text())
                dialog.reject()

        QTimer.singleShot(0, inspect_about)
        app.btn_about.click()
        check('关于显示版本和检查更新入口', about_text == [f'版本 v{qapp.applicationVersion()}'])

        # —— 启动时不记忆上次扫描的文件夹 ——
        check("启动时文件夹列表为空", len(app.get_roots()) == 0,
              f"roots={app.get_roots()}")

        # —— 扫描 ——
        app.add_folders([str(scan_dir)])
        app.cfg["qr"]["enabled"] = True
        app.cfg["ocr"]["enabled"] = False
        app.cfg["_enable_filename"] = True
        app.cfg["_enable_shape"] = True
        app.start_scan()
        done = pump(until=lambda: "扫描完成" in app.status.text(), timeout=90)
        check("扫描完成", done)
        check("网格随命中出现", len(app.model.items) > 0, f"model={len(app.model.items)}")
        check("命中数正确(3 广告)", len(app.items) == 3, f"items={len(app.items)}")
        check("网格项数=命中数", app.model.rowCount() == len(app.items),
              f"rows={app.model.rowCount()}")
        check("正常图不进网格", all("normal_01" not in it["path"] for it in app.items))
        check("状态栏构成明示", "广告" in app.status.text() and "疑似" in app.status.text(),
              app.status.text())
        check("扫描按钮恢复可用", app.btn_scan.isEnabled())

        # —— 文件夹 chip（已导入文件夹 + 每个文件夹的扫描进度）——
        chips = app.folder_bar._chips
        check("已导入文件夹显示为 chip", len(chips) >= 1, f"chips={list(chips.keys())}")
        chip_texts = [c.text() for c in chips.values()]
        check("chip 显示扫描完成打勾", all("✓" in t for t in chip_texts), chip_texts)
        check("chip 带张数", all(any(ch.isdigit() for ch in t) for t in chip_texts), chip_texts)

        # —— 筛选 ——
        app.f_verdict.setCurrentIndex(1)  # 广告
        pump(0.2)
        check("筛选-广告", all(it["verdict"] == "ad" for it in app.model.items) and len(app.model.items) > 0,
              f"rows={len(app.model.items)}")
        app.f_verdict.setCurrentIndex(0)
        pump(0.2)
        check("筛选-全部恢复", len(app.model.items) == len(app.items))

        # —— 预览 ——
        app.grid.setCurrentIndex(app.model.index(0, 0))
        app._flush_preview()
        pump(0.7)
        check("预览加载成功", app.preview.pixmap() is not None and not app.preview.pixmap().isNull())
        check("预览信息面板有内容", len(app.info.toPlainText().strip()) > 0)
        first = app.model.items[0]["path"]
        app.step(1)
        pump(0.4)
        check("下一张切换", app.grid.currentIndex().row() == 1)
        app.step(-1)
        pump(0.4)
        check("上一张切换", app.grid.currentIndex().row() == 0)

        # —— 勾选 ——
        app.clear_sel()
        from PySide6.QtTest import QTest
        QTest.keyClick(app.grid, Qt.Key_Space)
        pump(0.15)
        check("空格勾选当前项", len(app.model.checked) == 1, f"checked={len(app.model.checked)}")
        QTest.keyClick(app.grid, Qt.Key_Space)
        pump(0.15)
        check("空格取消勾选", len(app.model.checked) == 0)

        # 勾选圈点击（卡片左上角圆圈）
        idx0 = app.model.index(0, 0)
        vr = app.grid.visualRect(idx0)
        from PySide6.QtCore import QPoint
        pos = QPoint(vr.left() + 13 + 11, vr.top() + 13 + 11)
        QTest.mouseClick(app.grid.viewport(), Qt.LeftButton, Qt.NoModifier, pos)
        pump(0.15)
        check("点击圆圈勾选", len(app.model.checked) == 1, f"checked={len(app.model.checked)}")

        app.select_all()
        check("全选", len(app.model.checked) == len(app.model.items))
        app.select_all()
        check("全选再按=取消全选", len(app.model.checked) == 0)
        app.select_all()
        app.invert_sel()
        check("反选", len(app.model.checked) == 0, f"checked={len(app.model.checked)}")
        app.invert_sel()
        check("反选再反选=全选", len(app.model.checked) == len(app.model.items))
        app.clear_sel()
        check("清除选择", len(app.model.checked) == 0)

        # —— 多选（Ctrl/框选）自动勾选 ——
        from PySide6.QtCore import QItemSelection, QItemSelectionModel
        app.clear_sel()
        app.grid.clearSelection()
        sel = QItemSelection(app.model.index(0, 0), app.model.index(1, 0))
        app.grid.selectionModel().select(sel, QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
        pump(0.15)
        check("多选自动勾选", len(app.model.checked) == 2, f"checked={len(app.model.checked)}")
        app.clear_sel()
        app.grid.clearSelection()

        # —— 上一张 / 下一张按钮 ——
        app.grid.setCurrentIndex(app.model.index(0, 0))
        app.btn_next.click()
        pump(0.3)
        check("下一张按钮", app.grid.currentIndex().row() == 1)
        app.btn_prev.click()
        pump(0.3)
        check("上一张按钮", app.grid.currentIndex().row() == 0)

        # —— 双击开大图 ——
        app.grid.setCurrentIndex(app.model.index(0, 0))
        app.grid.doubleClicked.emit(app.model.index(0, 0))
        pump(0.4)
        bw2 = getattr(app, "_big_win", None)
        check("双击开大图", bw2 is not None and isinstance(bw2, Lightbox))
        if bw2 is not None:
            lb = bw2
            lb.show()
            from PySide6.QtCore import QPoint
            class _W:
                def __init__(s, dy): s._dy = dy
                def angleDelta(s): return QPoint(0, s._dy)
                def position(s): return QPoint(lb.width() // 2, lb.height() // 2)
            s0 = lb.scale
            lb.wheelEvent(_W(240)); lb.wheelEvent(_W(240))
            check("滚轮放大", lb.scale > s0, f"{s0}->{lb.scale}")
            class _D:
                def position(s): return QPoint(lb.width() // 2, lb.height() // 2)
            lb.mouseDoubleClickEvent(_D())
            check("双击回缩 1.0", lb.scale == 1.0, lb.scale)
            lb.mouseDoubleClickEvent(_D())
            check("双击放大 1.25", abs(lb.scale - 1.25) < 0.01, lb.scale)
            if app.model.rowCount() >= 2:
                p0 = lb.path
                lb._nav(1)
                check("Lightbox 切换下一张", lb.path != p0, lb.path)
                # ←→ 方向键翻页（清单 4：方向键联动）
                p1 = lb.path
                lb.keyPressEvent(type("K", (), {"key": lambda self: Qt.Key_Right})())
                check("Lightbox 方向键翻页", lb.path != p1 or app.model.rowCount() < 2, lb.path)
            lb.keyPressEvent(type("K", (), {"key": lambda self: Qt.Key_Escape})())
            pump(0.3)
            try:
                gone = not lb.isVisible()
            except RuntimeError:
                gone = True
            check("Esc 关闭 Lightbox", gone)
        pump(0.2)

        # —— 操作日志面板 ——
        app.btn_log.setChecked(True)
        pump(0.2)
        check("日志面板展开", app.log.isVisible() and app.log.height() > 60,
              f"visible={app.log.isVisible()} h={app.log.height()}")
        check("日志有内容", len(app.log.toPlainText().strip()) > 0, app.log.toPlainText()[:40])
        app.btn_log.setChecked(False)
        pump(0.2)
        check("日志面板收起", not app.log.isVisible())

        # —— 相似组 ——
        sim_ok = pump(until=lambda: bool(app.similar_groups), timeout=30)
        check("相似聚类完成", sim_ok)
        pair = [g for g in app.similar_groups
                if any("type2_长条贴图" in p for p in g) and any("copy_type2" in p for p in g)]
        check("同图副本聚成一组", len(pair) == 1, f"groups={app.similar_groups}")
        check("卡片相似标注", bool(app.model.sim_map), f"map={app.model.sim_map}")
        app.select_similar_groups()
        check("选相似组批量勾选", len(app.model.checked) >= 2, f"n={len(app.model.checked)}")
        app.clear_sel()

        # —— 卡片 tooltip 与拖拽 mime 解析（清单 4 / 2）——
        tip = app.model.data(app.model.index(0, 0), Qt.ToolTipRole)
        check("卡片 tooltip 有内容", bool(tip) and len(str(tip)) > 10, str(tip)[:40])
        from PySide6.QtCore import QMimeData, QUrl
        md = QMimeData()
        md.setUrls([QUrl.fromLocalFile(str(scan_dir)),
                    QUrl.fromLocalFile(str(scan_dir / "sub"))])
        dirs = af.collect_dirs(md)
        check("拖拽文件夹解析", len(dirs) >= 1
              and all(Path(d).is_dir() for d in dirs), f"{dirs}")

        # —— 主题切换 ——
        t0_dark = isDarkTheme()
        app.toggle_theme()
        pump(0.2)
        check("主题切换生效", isDarkTheme() != t0_dark)
        app.toggle_theme()
        pump(0.2)

        # —— 大图窗口：连开两次不崩（WA_DeleteOnClose 后引用保护）——
        app.grid.setCurrentIndex(app.model.index(0, 0))
        app.open_big()
        pump(0.35)
        try:
            app.open_big()
            big_ok = True
        except RuntimeError:
            big_ok = False
        check("大图连开两次不崩", big_ok)
        bw = getattr(app, "_big_win", None)
        if bw is not None:
            try:
                bw.close()
            except RuntimeError:
                pass
        pump(0.2)

        # —— 标记广告 / 保留 ——
        app.clear_sel()
        n_mark = len(app.items)
        app.grid.setCurrentIndex(app.model.index(0, 0))
        app.mark_current(True)
        pump(0.1)
        check("标记广告=勾选", len(app.checked) >= 1)
        app.clear_sel()
        app.grid.setCurrentIndex(app.model.index(0, 0))
        app.mark_current(False)
        pump(0.15)
        check("保留=移出当前结果", len(app.items) == n_mark - 1,
              f"items={len(app.items)} expect={n_mark - 1}")

        # —— 增量二次扫描（缓存秒开，被保留的图会重新命中）——
        t_scan = time.time()
        app.start_scan()
        done2 = pump(until=lambda: "扫描完成" in app.status.text(), timeout=60)
        elapsed2 = time.time() - t_scan
        check("二次扫描完成", done2)
        check("二次扫描结果一致", len(app.items) == n_mark, f"items={len(app.items)} expect={n_mark}")
        check("二次扫描快速(缓存)", elapsed2 < 15, f"{elapsed2:.1f}s")

        # —— 配置弹窗：保存生效 ——
        from PySide6.QtWidgets import QListWidgetItem as _LWI
        dlg3 = app.build_config()
        newdir = tmp / "新文件夹"
        newdir.mkdir()
        it3 = _LWI(str(newdir))
        it3.setData(Qt.UserRole, str(newdir))
        dlg3.folder_list.addItem(it3)
        dlg3.ocr_scope.setCurrentIndex(0)
        ok_save = dlg3.validate()
        pump(0.15)
        check("配置保存返回真", ok_save is True)
        check("配置保存后 roots 生效", str(newdir) in app.get_roots())
        check("全图兜底开关已接线", app.cfg["ocr"]["full_image_if_nothing"] is False)

        # —— 移除文件夹 ——
        n_roots_before = len(app.get_roots())
        app.remove_folder(str(newdir))
        pump(0.1)
        check("移除文件夹生效", len(app.get_roots()) == n_roots_before - 1
              and str(newdir) not in app.get_roots())

        # —— chip 上的 ✕ 一键移除 ——
        tmp_rm = tmp / "临时文件夹X"
        tmp_rm.mkdir()
        app.add_folders([str(tmp_rm)])
        pump(0.1)
        keys_rm = [k for k in app.folder_bar._chips if "临时文件夹X" in k]
        check("chip 有 ✕ 按钮", bool(keys_rm) and hasattr(app.folder_bar._chips[keys_rm[0]], "btn_x"),
              f"chips={list(app.folder_bar._chips.keys())}")
        if keys_rm:
            app.folder_bar._chips[keys_rm[0]].btn_x.click()
            pump(0.1)
            check("点击 ✕ 移除文件夹", str(tmp_rm) not in app.get_roots(),
                  f"roots={app.get_roots()}")
        app._roots = [r for r in app.get_roots() if r != str(newdir)]
        app.cfg["ocr"]["full_image_if_nothing"] = True

        # —— 识别开关真的生效（审计修复项：此前勾掉仍执行）——
        app.cfg["_enable_filename"] = False
        app.cfg["_enable_shape"] = False
        app.start_scan()
        pump(until=lambda: "扫描完成" in app.status.text(), timeout=60)
        check("关掉形状/文件名后命中大幅减少", len(app.items) < n_mark,
              f"items={len(app.items)} expect<{n_mark}")
        app.cfg["_enable_filename"] = True
        app.cfg["_enable_shape"] = True
        app.start_scan()
        pump(until=lambda: "扫描完成" in app.status.text(), timeout=60)
        check("恢复开关后重新命中", len(app.items) == n_mark, f"items={len(app.items)}")

        # —— 处置（隔离，指向扫描根盘根）——
        app.btn_dr.setChecked(True)
        check("分段按钮 setChecked 切回收站", app._current_disposal() == "recycle")
        app.btn_dq.setChecked(True)
        check("分段按钮 setChecked 切回隔离", app._current_disposal() == "quarantine")
        app.select_all()
        n_before = len(app.items)
        app.execute_disposal()
        pump(until=lambda: "处置完成" in app.status.text(), timeout=60)
        check("处置完成状态", "处置完成" in app.status.text(), app.status.text())
        check("网格随处置移除", len(app.items) == 0, f"items={len(app.items)}")
        check("网格已清空", app.model.rowCount() == 0)
        ipath = app._quarantine_root()
        check("隔离区指向专用测试目录", ipath == tmp / 'quarantine' and ipath.exists(), str(ipath))
        man = ipath / "manifest.json" if ipath.exists() else Path("_none_")
        n_added = 0
        if man.exists():
            entries = json.loads(man.read_text(encoding="utf-8")).get("items", [])
            n_added = sum(1 for e in entries
                          if str(scan_dir) in str(e.get("orig", e.get("src", ""))) or
                          "photos" in str(e.get("orig", e.get("src", ""))))
        check("处置清单含本次文件", n_added >= n_before, f"added={n_added} expect>={n_before}")
        # —— 恢复隔离区：文件应回到原位 ——
        if ipath.exists():
            restored_n, rerrs = af.restore_quarantine(ipath, af.log_jsonl)
            check("恢复隔离区", restored_n >= n_before and not rerrs,
                  f"restored={restored_n} errs={rerrs[:2]}")
            check("文件已回原位", (scan_dir / "type1_拼图引流.jpg").exists())
        # 清理隔离产物（仅当目录里全是本次测试产生的文件，防止误删真实隔离区）
        try:
            if ipath.exists():
                leftovers = [p for p in ipath.rglob("*") if p.is_file() and p.name != "manifest.json"]
                if not leftovers:
                    shutil.rmtree(ipath, ignore_errors=True)
        except Exception:
            pass

        # —— 暂停 / 继续 ——
        slow_src = next(iter(sorted(src_dir.glob("real4*.jpg"))), None) \
            or next(iter(sorted(src_dir.glob("real*.jpg"))), None) \
            or src_dir / "type1_拼图引流.jpg"   # 无真实样本时用合成拼图（文件名不含引流词则走 OCR）
        slow_dir = tmp / "慢相册"
        slow_dir.mkdir()
        for k in range(16):
            shutil.copy(slow_src, slow_dir / f"{k}_r4.jpg")
        app._roots = [str(slow_dir)]
        app.folder_bar.rebuild()   # 直接改 _roots 后须重建 chips（正常流程走 add_folders 会自动重建）
        app.cfg["ocr"]["enabled"] = True
        app.cfg["qr"]["enabled"] = True
        analyze = af.analyze_file

        def paced_analyze(*args):
            # 保证快速解码的样本也留出可暂停的窗口，仍执行实际识别。
            time.sleep(.2)
            return analyze(*args)

        af.analyze_file = paced_analyze
        try:
            app.start_scan()
            started = pump(until=lambda: app._last_progress >= 3, timeout=60)
            cur_label = app.folder_bar.lbl_current.text()
            check("扫描中显示当前文件", "正在扫描" in cur_label and "." in cur_label, cur_label)
            active = [c for c in app.folder_bar._chips.values() if c.property("active")]
            check("当前文件夹 chip 高亮", bool(active), f"active={len(active)}")
            app.toggle_pause()
            pump(0.3)
            p1 = app._last_progress
            check("暂停按钮变继续", app.btn_pause.text() == "继续", app.btn_pause.text())
            pump(1.6)
            p2 = app._last_progress
            # 暂停后仅等待已在途的任务结束，不能提前完成所有文件。
            check("暂停后进度停住", started and (p2 - p1) <= 6 and app._scan_running(), f"p1={p1} p2={p2}")
            app.toggle_pause()
            finished = pump(until=lambda: app._scan_outcome == 'complete', timeout=20)
        finally:
            af.analyze_file = analyze
        check("继续后扫描完成", finished, app.status.text()[:40])
        check("暂停按钮复位", app.btn_pause.text() == "暂停" and not app.btn_pause.isEnabled())

        # —— 处置方式三个按钮 ——
        check("处置方式三个可见按钮",
              app.btn_dq.isVisible() and app.btn_dr.isVisible() and app.btn_dd.isVisible())
        app.seg_disposal.set_index(2)
        check("处置方式切换生效", app._current_disposal() == "delete")
        app.seg_disposal.set_index(0)
        check("处置方式切回隔离", app._current_disposal() == "quarantine")

        # —— 配置弹窗 ——
        dlg = app.build_config()
        check("配置弹窗含文件夹项", dlg.folder_list.count() >= 1, f"count={dlg.folder_list.count()}")
        check("配置弹窗识别开关", dlg.cb_qr is not None and dlg.cb_ocr is not None)
        dlg.close()

        # —— 规则弹窗：Pivot 切换 + 无效正则 ——
        dlg2 = app.build_rule_editor()
        before = dlg2.stack.currentWidget()
        dlg2.pivot.setCurrentItem("ocr_keywords")
        pump(0.15)
        check("规则标签切换生效", dlg2.stack.currentWidget() is not before)
        page_t = dlg2._pages["filename_rules"]["table"]
        r = page_t.rowCount()
        page_t.setRowCount(r + 1)
        from PySide6.QtWidgets import QTableWidgetItem as _QI
        page_t.setItem(r, 0, _QI(r"坏正则(["))
        check("无效正则拒收", dlg2.do_save() is False)
        dlg2.close()

        # —— 排序 ——
        app.f_sort.setCurrentIndex(1)  # 名称
        pump(0.2)
        names = [Path(it["path"]).name.lower() for it in app.model.items]
        check("按名称排序", names == sorted(names), names[:3])
        app.f_sort.setCurrentIndex(4)  # 分数
        pump(0.2)
        scores = [it.get("score", 0) for it in app.model.items]
        check("按分数排序", scores == sorted(scores, reverse=True), scores[:3])
        app.f_sort.setCurrentIndex(0)
        pump(0.2)

        # —— 扫描历史 ——
        hist = af.load_history()
        check("扫描历史已记录", len(hist) >= 2, f"n={len(hist)}")
        check("历史记录含耗时与命中",
              all("duration" in h and "hits" in h for h in hist))
        dlg_h = HistoryDialog(app)
        check("历史弹窗行数=记录数", dlg_h.table.rowCount() == len(hist),
              f"{dlg_h.table.rowCount()} vs {len(hist)}")
        dlg_h.close()

        # —— 导出报告 ——
        out_csv = tmp / "report.csv"
        _orig_save = QFileDialog.getSaveFileName
        _orig_open = QFileDialog.getOpenFileName
        QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (str(out_csv), "csv"))
        try:
            app.export_report()
        finally:
            QFileDialog.getSaveFileName = _orig_save
        check("导出 CSV 生成", out_csv.exists())
        if out_csv.exists():
            rows = out_csv.read_text(encoding="utf-8-sig").strip().splitlines()
            check("CSV 行数=命中+表头", len(rows) == len(app.model.items) + 1,
                  f"rows={len(rows)} items={len(app.model.items)}")

        # —— Lightbox 图内处置（保留 / 标记广告）——
        app.grid.setCurrentIndex(app.model.index(0, 0))
        p0 = app.model.items[0]["path"]
        lb2 = Lightbox(app, p0, parent=app)
        pump(0.3)
        n_bm = len(app.items)
        lb2._mark(False)
        pump(0.2)
        check("Lightbox 保留移出列表", len(app.items) == n_bm - 1,
              f"{n_bm}->{len(app.items)}")
        check("Lightbox 保留后跳到下一张", lb2.path != p0, lb2.path)
        lb2._mark(True)
        pump(0.2)
        check("Lightbox 标记广告=勾选", lb2.path in app.model.checked)
        try:
            lb2.close()
        except RuntimeError:
            pass
        pump(0.2)

        # —— 撤销处置（隔离）——
        app.seg_disposal.set_index(0)
        app.select_all()
        pump(0.15)
        app.execute_disposal()
        pump(until=lambda: "处置完成" in app.status.text(), timeout=60)
        check("隔离后撤销按钮可用", app.btn_undo.isEnabled())
        undo_srcs = list(app._undo_batch[1]) if app._undo_batch else []
        app.undo_disposal()
        pump(until=lambda: "恢复" in app.status.text(), timeout=60)
        check("撤销处置完成", "恢复" in app.status.text(), app.status.text())
        check("撤销后文件回原位", all(Path(p).exists() for p in undo_srcs) and len(undo_srcs) > 0,
              f"n={len(undo_srcs)}")
        ipath2 = app._quarantine_root()
        try:
            if ipath2.exists():
                leftovers = [p for p in ipath2.rglob("*") if p.is_file() and p.name != "manifest.json"]
                if not leftovers:
                    shutil.rmtree(ipath2, ignore_errors=True)
        except Exception:
            pass

        # —— 隔离区管理对话框（还原选中 / 删除选中）——
        qtest = tmp / "qtest"
        qtest.mkdir()
        (qtest / "a.jpg").write_bytes(b"x")
        (qtest / "b.jpg").write_bytes(b"y")
        (qtest / "manifest.json").write_text(json.dumps({"items": [
            {"src": str(scan_dir / "a.jpg"), "dst": str(qtest / "a.jpg"), "time": "2026-01-01 00:00:00"},
            {"src": str(scan_dir / "b.jpg"), "dst": str(qtest / "b.jpg"), "time": "2026-01-01 00:00:01"},
        ]}, ensure_ascii=False), encoding="utf-8")
        dlg_q = QuarantineDialog(app, qtest)
        app._qdlg = dlg_q
        check("隔离区条目加载", dlg_q.table.rowCount() == 2, f"rows={dlg_q.table.rowCount()}")
        dlg_q.table.selectRow(0)
        pump(0.1)
        dlg_q._restore_selected()
        ok_rs = pump(until=lambda: (scan_dir / "a.jpg").exists(), timeout=10)
        check("隔离区还原选中", ok_rs and (scan_dir / "a.jpg").exists())
        pump(0.3)
        check("还原后清单剩 1 项", dlg_q.table.rowCount() == 1, f"rows={dlg_q.table.rowCount()}")
        dlg_q.table.selectRow(0)
        pump(0.1)
        dlg_q._delete_selected()
        ok_dl = pump(until=lambda: not (qtest / "b.jpg").exists(), timeout=10)
        check("隔离区彻底删除选中", ok_dl)
        app._qdlg = None
        dlg_q.close()

        # —— 规则测试器 ——
        dlg3 = app.build_rule_editor()
        dlg3.pivot.setCurrentItem("tester")
        pump(0.15)
        dlg3.t_name.setText("normal.jpg")
        dlg3.t_in.setPlainText("免费发布 关注我的频道 t.me/demo 扫码关注")
        dlg3._run_test()
        out_t = dlg3.t_out.toPlainText()
        check("测试器判定广告", "广告" in out_t, out_t[:60])
        check("测试器显示得分", "OCR 得分" in out_t)
        dlg3.t_in.setPlainText("今天天气不错适合出门")
        dlg3._run_test()
        check("测试器判定正常", "正常" in dlg3.t_out.toPlainText(),
              dlg3.t_out.toPlainText()[:60])
        pt = dlg3._pages["whitelist_rules"]["table"]
        r = pt.rowCount()
        pt.setRowCount(r + 1)
        pt.setItem(r, 0, _QI("白样本"))
        pt.setItem(r, 1, _QI("测试白名单"))
        dlg3.t_name.setText("白样本_01.jpg")
        dlg3.t_in.setPlainText("t.me/demo 免费发布")
        dlg3._run_test()
        check("白名单优先放行", "白名单" in dlg3.t_out.toPlainText(),
              dlg3.t_out.toPlainText()[:60])
        dlg3.close()

        # —— 配置导入导出 ——
        cfg_backup = json.loads(json.dumps(app.cfg))
        dlg4 = app.build_config()
        cfg_out = tmp / "cfg_export.json"
        QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (str(cfg_out), "json"))
        try:
            dlg4._export_cfg()
        finally:
            QFileDialog.getSaveFileName = _orig_save
        check("配置导出文件生成", cfg_out.exists())
        exported = json.loads(cfg_out.read_text(encoding="utf-8")) if cfg_out.exists() else {}
        check("导出配置含词库", "ocr_keywords" in exported)
        exported["ocr_keywords"] = exported.get("ocr_keywords", [])[:1]
        cfg_in = tmp / "cfg_import.json"
        cfg_in.write_text(json.dumps(exported, ensure_ascii=False), encoding="utf-8")
        QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (str(cfg_in), "json"))
        try:
            dlg4._import_cfg()
        finally:
            QFileDialog.getOpenFileName = _orig_open
        check("导入后词库生效", len(app.cfg.get("ocr_keywords", [])) == 1,
              f"n={len(app.cfg.get('ocr_keywords', []))}")
        app.cfg.clear()
        app.cfg.update(cfg_backup)
        dlg4.close()

        # —— 标题栏几何：三按钮必须贴右边缘，且随窗口宽度同步 ——
        tb = app._titlebar
        check("标题栏宽度=窗口宽度", tb.width() == app.width(),
              f"tb={tb.width()} win={app.width()}")
        cr = tb.btn_close.geometry().right()
        check("关闭按钮贴右边缘", abs(cr - (app.width() - 1)) <= 2, f"right={cr} win={app.width()}")
        check("按钮顺序 最小<最大<关闭",
              tb.btn_min.geometry().x() < tb.btn_max.geometry().x() < tb.btn_close.geometry().x(),
              f"{tb.btn_min.geometry().x()}/{tb.btn_max.geometry().x()}/{tb.btn_close.geometry().x()}")
        bg = tb.brand.geometry()
        bc = bg.x() + bg.width() // 2
        check("品牌标题居中(偏差≤3)", abs(bc - app.width() // 2) <= 3,
              f"brand_center={bc} win_center={app.width() // 2}")
        w0, h0 = app.width(), app.height()
        app.resize(1200, 800)
        pump(0.4)
        cr2 = tb.btn_close.geometry().right()
        check("缩放后标题栏同步", tb.width() == app.width() and abs(cr2 - (app.width() - 1)) <= 2,
              f"tb={tb.width()} win={app.width()} right={cr2}")
        app.resize(w0, h0)
        pump(0.3)

        # —— 单一固定布局：无侧栏（导航与顶栏/底栏重复，用户决定删除），详情常驻 + 底部停靠 ——
        check("固定布局：无侧栏", app.lm.sidebar is None)
        check("固定布局：详情常驻", app.detail.isVisible() and 320 <= app.detail.width() <= 520,
              f"w={app.detail.width()}")
        check("固定布局：底部停靠", app.lm._float_bar is None)
        check("固定布局：无布局按钮", not hasattr(app, "btn_layout"))
        # set_layout 幂等：任意旧调用都不改变形态、勾选不丢
        app.model.checked = {"__t1__", "__t2__"}
        app.checked = app.model.checked
        n_sel = len(app.model.checked)
        for _ in range(3):
            app.set_layout("gallery"); pump(0.15); app.set_layout("studio"); pump(0.15)
        check("set_layout 幂等形态不变", app.layout_mode == "workbench"
              and app.detail.isVisible() and app.lm.sidebar is None, app.layout_mode)
        check("重复调用勾选保留", len(app.model.checked) == n_sel,
              f"{n_sel}->{len(app.model.checked)}")

        # —— 命令面板（⌘K）：布局命令已随骨架一起删除 ——
        app.open_palette()
        pump(0.25)
        has_layout_cmd = any("布局" in app._palette.list.item(i).text()
                             for i in range(app._palette.list.count()))
        check("命令面板无布局命令", not has_layout_cmd)
        # 右键菜单：打开源文件文件夹（用户需求）——方法存在且能正确解析路径
        check("右键打开源文件文件夹入口", hasattr(app, "open_item_folder"))
        # 框选矩形自绘：原生绘制不认 palette（windows11 style 画深色块）
        check("框选矩形为自绘 overlay", app._sel_band is not None
              and not app.grid.isSelectionRectVisible())
        ar, ag, ab = CDST.accent_rgb(isDarkTheme())
        check("框选 overlay 配色与当前主题一致", f"{ar},{ag},{ab}" in app._sel_band.styleSheet(),
              app._sel_band.styleSheet()[:50])
        # 锁死"QColor 不能直接吃 rgba 浮点 alpha"这个坑（曾致选中卡整卡被刷黑）
        parsed_color = _qc("rgba(217,119,87,0.06)")
        check("颜色解析 rgba 浮点 alpha", parsed_color.isValid() and parsed_color.red() == 217 and parsed_color.alpha() == 15,
              str(parsed_color.getRgb()))
        check("颜色解析 hex 正常", _qc("#FFFFFF").getRgb() == (255, 255, 255, 255))
        if app.model.items:
            import pathlib as _pl
            _folder = _pl.Path(app.model.items[0]["path"]).parent
            check("源文件夹路径可解析", _folder.is_dir(), str(_folder)[:40])
        check("命令面板打开", app._palette is not None and app._palette.list.count() >= 12,
              f"n={app._palette.list.count() if app._palette else 0}")
        if app._palette is not None:
            app._palette.edit.setText("隔离")
            pump(0.15)
            check("命令面板过滤", 0 < app._palette.list.count() < 17,
                  f"n={app._palette.list.count()}")
            app._palette.edit.setText("")
            pump(0.1)

        # —— 空状态 ——
        app.items = []
        app.model.reset_items([])
        app.refresh()
        pump(0.3)
        check("无结果时空状态显示", app._empty.isVisible())

        # —— 色彩层级（语义色体系）——
        import cds_tokens as _CDST
        _dark = isDarkTheme()
        # 1. 状态胶囊：完成 → 绿；进行中 → 品牌橙；就绪 → 灰
        app.set_status("扫描完成 · 命中 2（广告 1 / 疑似 1）")
        pump(0.1)
        ok_fg, ok_fill, _ = _CDST.sem(_dark, "ok")
        check("状态胶囊完成=绿", app._status_role == "ok" and ok_fill in app.status_pill.styleSheet())
        app.set_status("正在收集文件…")
        pump(0.1)
        clay_fg, clay_fill, _ = _CDST.sem(_dark, "clay")
        check("状态胶囊进行中=橙", app._status_role == "clay" and clay_fill in app.status_pill.styleSheet())
        app.set_status("已取消")
        pump(0.1)
        check("状态胶囊取消=琥珀", app._status_role == "warn")
        app.set_status("就绪")
        pump(0.1)
        check("状态胶囊就绪=灰", app._status_role == "gray")
        # 2. 计数药丸：已选 >0 → 品牌橙，0 → 灰
        app.checked.clear()
        app.checked.add("some://path")
        app._update_count_label()
        pump(0.1)
        check("已选药丸非零=橙", clay_fill in app.pill_sel.styleSheet())
        app.checked.clear()
        app._update_count_label()
        gray_fg, gray_fill, _ = _CDST.sem(_dark, "gray")
        check("已选药丸为零=灰", gray_fill in app.pill_sel.styleSheet(),
              f"expect {gray_fill} got {app.pill_sel.styleSheet()[:90]}")
        # 3. 判定色与品牌橙分离：广告徽标用红系，不再复用 clay
        ad_fg, _, _ = _CDST.sem(_dark, "ad")
        clay_fg2 = _CDST.c(_dark, CDSTT.clay)
        check("广告判定色≠品牌橙", ad_fg.lower() != clay_fg2.lower(),
              f"ad={ad_fg} clay={clay_fg2}")
        # 4. 详情头徽标语义化
        app._paint_detail_badge({"verdict": "ad", "score": 98})
        pump(0.1)
        check("详情徽标含判定文字", "广告" in app.detail_badge.text())

    finally:
        if app is not None:
            try:
                app._cache.close()
            except Exception:
                pass
            app.close()
            qapp.processEvents()
        af.CACHE_PATH, af.CONFIG_PATH, af.LOG_PATH, af.HISTORY_PATH = _c, _cf, _l, _h
        shutil.rmtree(tmp, ignore_errors=True)

    passed = sum(1 for _, ok in results if ok)
    print(f"\nGUI 功能自测：{passed}/{len(results)} 通过" + ("" if passed == len(results) else " ❌"))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    run_gui()
