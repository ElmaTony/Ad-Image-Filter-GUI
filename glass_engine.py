# -*- coding: utf-8 -*-
"""Apple 液态玻璃光学渲染引擎。

提供真实背景模糊、Vibrancy 饱和度提振、圆角弧面边缘柱面折射、
微弱镜面色散、空间环境光网画布、鼠标跟随动态高光及 Windows 11 DWM 原生适配。
在离屏测试与 Windows 10/11 均安全运行，缺失可选依赖时优雅降级。
"""
from __future__ import annotations

import ctypes
import re
import sys
import threading
from collections import OrderedDict
from functools import lru_cache

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QRegion,
)
from PySide6.QtWidgets import QApplication, QWidget

import cds_tokens as CDST
from cds_tokens import T as CDSTT

try:
    import cv2  # type: ignore
    import numpy as np  # type: ignore
    _HAS_CV2 = True
except Exception:
    cv2 = None
    np = None
    _HAS_CV2 = False


_RGBA_RE = re.compile(
    r"^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)"
    r"(?:\s*,\s*([\d.]+))?\s*\)$"
)


@lru_cache(maxsize=256)
def _parse_rgba_tuple(s: str) -> tuple[int, int, int, int]:
    m = _RGBA_RE.match(s)
    if m:
        r, g, b = (int(float(m.group(i))) for i in (1, 2, 3))
        a = m.group(4)
        if a is None:
            return (r, g, b, 255)
        af = float(a)
        alpha = int(round(af * 255)) if af <= 1.0 else int(af)
        return (r, g, b, max(0, min(255, alpha)))
    col = QColor(s)
    return col.getRgb() if col.isValid() else (0, 0, 0, 0)


def parse_color(css_or_color) -> QColor:
    """安全解析 #RRGGBB / CSS rgba(r,g,b,float) / QColor。"""
    if isinstance(css_or_color, QColor):
        return QColor(css_or_color)
    return QColor(*_parse_rgba_tuple(str(css_or_color or "").strip()))


_CAPTURE_TLS = threading.local()
_AMBIENT_CACHE: "OrderedDict[tuple, QPixmap]" = OrderedDict()
_AMBIENT_CACHE_MAX = 8
_REFRACT_GRID_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_REFRACT_GRID_MAX = 12


def _qimage_to_rgba_array(image: QImage):
    """将 QImage 安全转为独立的 uint8 RGBA numpy 数组（兼容行对齐 stride）。"""
    img = image.convertToFormat(QImage.Format_RGBA8888)
    w, h = img.width(), img.height()
    if w <= 0 or h <= 0:
        return None
    bpl = img.bytesPerLine()
    ptr = img.constBits()
    raw = np.frombuffer(ptr, dtype=np.uint8, count=bpl * h)
    if bpl == w * 4:
        return raw.reshape((h, w, 4)).copy()
    return raw.reshape((h, bpl))[:, : w * 4].reshape((h, w, 4)).copy()


def _build_refraction_maps(w: int, h: int, corner_radius: float, refract_px: float):
    """构造圆角矩形弧面边缘柱面折射映射表（按尺寸与参数缓存）。"""
    key = (int(w), int(h), round(float(corner_radius), 1), round(float(refract_px), 2))
    cached = _REFRACT_GRID_CACHE.get(key)
    if cached is not None:
        _REFRACT_GRID_CACHE.move_to_end(key)
        return cached

    hw, hh = w * 0.5, h * 0.5
    rad = max(0.0, min(float(corner_radius), hw, hh))
    band = max(4.0, min(w, h) * 0.14)
    strength_px = max(0.0, float(refract_px))

    ys = np.arange(h, dtype=np.float32)[:, None] + 0.5
    xs = np.arange(w, dtype=np.float32)[None, :] + 0.5
    dx = xs - hw
    dy = ys - hh
    adx = np.abs(dx) - (hw - rad)
    ady = np.abs(dy) - (hh - rad)
    ox = np.maximum(adx, 0.0)
    oy = np.maximum(ady, 0.0)
    out_dist = np.hypot(ox, oy)
    in_dist = np.minimum(np.maximum(adx, ady), 0.0)
    sdf = out_dist + in_dist - rad  # 内部为负，边界为 0

    dist_in = np.maximum(0.0, -sdf)
    t = np.clip(1.0 - dist_in / band, 0.0, 1.0)
    # 模拟弧面玻璃边缘倒角折射曲线：外缘斜率最大，向内迅速归平
    profile = t * t * (1.25 - 0.25 * t)

    # 精确单位法线（指向形状内部）
    mag = np.maximum(out_dist, 1e-5)
    nx_corner = ox / mag
    ny_corner = oy / mag
    use_corner = (adx > 0.0) & (ady > 0.0)
    use_x = (~use_corner) & (adx >= ady)
    nx_abs = np.where(use_corner, nx_corner, np.where(use_x, 1.0, 0.0))
    ny_abs = np.where(use_corner, ny_corner, np.where(use_x, 0.0, 1.0))
    sx = np.where(dx >= 0.0, -1.0, 1.0)
    sy = np.where(dy >= 0.0, -1.0, 1.0)
    nx = nx_abs * sx
    ny = ny_abs * sy

    # 轻微向中心放大采样 + 边缘法向弯折（呈现真实凸面玻璃透镜感）
    map_x = (xs - 0.5) - nx * profile * strength_px
    map_y = (ys - 0.5) - ny * profile * strength_px
    # 边缘微弱色散偏移（红光外扩、蓝光内收，约 ±0.55px）
    disp = np.clip(1.0 - dist_in / max(2.5, band * 0.28), 0.0, 1.0) * min(0.65, strength_px * 0.14)
    rx = np.clip(map_x - nx * disp, 0.0, w - 1.0).astype(np.float32)
    ry = np.clip(map_y - ny * disp, 0.0, h - 1.0).astype(np.float32)
    gx = np.clip(map_x, 0.0, w - 1.0).astype(np.float32)
    gy = np.clip(map_y, 0.0, h - 1.0).astype(np.float32)
    bx = np.clip(map_x + nx * disp, 0.0, w - 1.0).astype(np.float32)
    by = np.clip(map_y + ny * disp, 0.0, h - 1.0).astype(np.float32)

    result = (rx, ry, gx, gy, bx, by)
    _REFRACT_GRID_CACHE[key] = result
    while len(_REFRACT_GRID_CACHE) > _REFRACT_GRID_MAX:
        _REFRACT_GRID_CACHE.popitem(last=False)
    return result


def blur_and_refract(
    image: QImage,
    *,
    radius: float = 22.0,
    saturate: float = 1.32,
    refract_px: float = 4.5,
    tint=None,
    corner_radius: float = 16.0,
) -> QPixmap:
    """对背景图像执行真实高斯模糊、Vibrancy 饱和度提振与圆角弧面边缘折射。"""
    if image is None or image.isNull() or image.width() <= 0 or image.height() <= 0:
        return QPixmap()

    dpr = max(1.0, float(image.devicePixelRatio()))
    pw, ph = image.width(), image.height()
    logical_w, logical_h = pw / dpr, ph / dpr
    scaled_cr = float(corner_radius) * dpr
    scaled_refract = float(refract_px) * dpr

    blurred_img: QImage | None = None
    if _HAS_CV2 and pw >= 4 and ph >= 4:
        try:
            rgba = _qimage_to_rgba_array(image)
            if rgba is not None:
                rgb = rgba[:, :, :3]
                # 按 0.25 降采样执行高速大核高斯模糊（平滑无条纹）
                sw = max(8, pw // 4)
                sh = max(8, ph // 4)
                small = cv2.resize(rgb, (sw, sh), interpolation=cv2.INTER_AREA)
                sigma = max(1.0, float(radius) * dpr * 0.25 * 0.55)
                k = max(3, int(round(sigma * 3.0)) * 2 + 1)
                k = min(k, 51)
                blurred_small = cv2.GaussianBlur(small, (k, k), sigmaX=sigma, sigmaY=sigma)

                # Apple Vibrancy 饱和度提振，消除磨砂后的灰蒙感
                if saturate != 1.0:
                    f = blurred_small.astype(np.float32)
                    luma = f[:, :, 0] * 0.2126 + f[:, :, 1] * 0.7152 + f[:, :, 2] * 0.0722
                    f = luma[:, :, None] + (f - luma[:, :, None]) * float(saturate)
                    blurred_small = np.clip(f, 0.0, 255.0).astype(np.uint8)

                full = cv2.resize(blurred_small, (pw, ph), interpolation=cv2.INTER_LINEAR)

                # 圆角边缘柱面折射 + 极克制的镜面色散
                if scaled_refract > 0.25 and pw >= 16 and ph >= 16:
                    rx, ry, gx, gy, bx, by = _build_refraction_maps(pw, ph, scaled_cr, scaled_refract)
                    out_r = cv2.remap(full[:, :, 0], rx, ry, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
                    out_g = cv2.remap(full[:, :, 1], gx, gy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
                    out_b = cv2.remap(full[:, :, 2], bx, by, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
                    out_rgb = np.stack((out_r, out_g, out_b), axis=-1)
                else:
                    out_rgb = full

                out_rgba = np.empty((ph, pw, 4), dtype=np.uint8)
                out_rgba[:, :, :3] = out_rgb
                out_rgba[:, :, 3] = 255
                blurred_img = QImage(out_rgba.data, pw, ph, pw * 4, QImage.Format_RGBA8888).copy()
        except Exception:
            blurred_img = None

    if blurred_img is None:
        # 降级路径：无 OpenCV 时使用 Qt 平滑降/升采样近似模糊
        sw = max(4, pw // 10)
        sh = max(4, ph // 10)
        tiny = image.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        blurred_img = tiny.scaled(pw, ph, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)

    out_pm = QPixmap(pw, ph)
    out_pm.fill(Qt.transparent)
    out_pm.setDevicePixelRatio(dpr)

    p = QPainter(out_pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    clip = QPainterPath()
    if corner_radius > 0:
        clip.addRoundedRect(QRectF(0.0, 0.0, logical_w, logical_h), float(corner_radius), float(corner_radius))
    else:
        clip.addRect(QRectF(0.0, 0.0, logical_w, logical_h))
    p.setClipPath(clip)
    blurred_img.setDevicePixelRatio(dpr)
    p.drawImage(QPointF(0.0, 0.0), blurred_img)
    if tint is not None:
        p.fillRect(QRectF(0.0, 0.0, logical_w, logical_h), parse_color(tint))
    p.end()
    return out_pm


def capture_backdrop(
    host: QWidget | None,
    target_rect: QRect,
    *,
    hide_widgets=(),
    margin: int = 0,
) -> QImage:
    """安全截取宿主窗口中 target_rect 对应的底层渲染画面（防重入递归）。"""
    if host is None or target_rect is None or target_rect.isEmpty():
        return QImage()
    if getattr(_CAPTURE_TLS, "active", False):
        return QImage()
    try:
        host_rect = host.rect()
        rect = target_rect.adjusted(-margin, -margin, margin, margin).intersected(host_rect)
        if rect.isEmpty() or rect.width() <= 0 or rect.height() <= 0:
            return QImage()
        dpr = max(1.0, min(3.0, float(host.devicePixelRatioF())))
        pw = max(1, int(round(rect.width() * dpr)))
        ph = max(1, int(round(rect.height() * dpr)))
        img = QImage(pw, ph, QImage.Format_ARGB32_Premultiplied)
        img.setDevicePixelRatio(dpr)
        img.fill(Qt.transparent)
    except RuntimeError:
        return QImage()

    prev_vis = []
    _CAPTURE_TLS.active = True
    try:
        for w in hide_widgets:
            if w is None:
                continue
            try:
                was = w.isVisible()
                prev_vis.append((w, was))
                if was:
                    w.setAttribute(Qt.WA_WState_Visible, False)
            except RuntimeError:
                continue
        host.render(img, QPoint(0, 0), QRegion(rect))
    except Exception:
        return QImage()
    finally:
        for w, was in prev_vis:
            try:
                if was:
                    w.setAttribute(Qt.WA_WState_Visible, True)
            except RuntimeError:
                continue
        _CAPTURE_TLS.active = False
    return img


def _token_or(dark: bool, name: str, fallback_light: str, fallback_dark: str) -> str:
    tok = getattr(CDSTT, name, None)
    if isinstance(tok, dict):
        return CDST.c(dark, tok)
    return fallback_dark if dark else fallback_light


def paint_ambient_canvas(
    painter: QPainter,
    rect: QRect | QRectF,
    dark: bool,
    *,
    translucent_for_dwm: bool = False,
) -> None:
    """绘制柔和多光源空间环境光网画布（带按尺寸与色盘缓存）。"""
    rf = QRectF(rect)
    w, h = int(round(rf.width())), int(round(rf.height()))
    if w <= 0 or h <= 0:
        return
    try:
        dev = painter.device()
        dpr = max(1.0, min(3.0, float(dev.devicePixelRatioF()))) if dev is not None else 1.0
    except Exception:
        dpr = 1.0

    pal_key = CDST.get_palette()
    cache_key = (w, h, bool(dark), pal_key, bool(translucent_for_dwm), round(dpr, 2))
    pm = _AMBIENT_CACHE.get(cache_key)
    if pm is not None:
        _AMBIENT_CACHE.move_to_end(cache_key)
        painter.drawPixmap(rf.topLeft(), pm)
        return

    pw = max(1, int(round(w * dpr)))
    ph = max(1, int(round(h * dpr)))
    pm = QPixmap(pw, ph)
    pm.fill(Qt.transparent)
    pm.setDevicePixelRatio(dpr)

    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    base_col = parse_color(CDST.c(dark, CDSTT.root_bg))
    if translucent_for_dwm:
        base_col.setAlphaF(0.76 if dark else 0.72)
    p.fillRect(QRectF(0, 0, w, h), base_col)

    # 三组柔和空间漫射光源，让上层磨砂玻璃呈现真实通透的冷暖色彩层次
    amb_a = parse_color(_token_or(dark, "ambient_a", "rgba(255,214,196,0.34)", "rgba(224,122,87,0.16)"))
    amb_b = parse_color(_token_or(dark, "ambient_b", "rgba(186,214,255,0.30)", "rgba(96,156,248,0.13)"))
    amb_c = parse_color(_token_or(dark, "ambient_c", "rgba(246,232,208,0.28)", "rgba(176,144,218,0.10)"))

    spots = (
        (w * 0.14, h * 0.08, max(w, h) * 0.62, amb_a),
        (w * 0.88, h * 0.22, max(w, h) * 0.56, amb_b),
        (w * 0.52, h * 0.96, max(w, h) * 0.68, amb_c),
    )
    for cx, cy, rad, col in spots:
        g = QRadialGradient(QPointF(cx, cy), rad)
        mid = QColor(col)
        mid.setAlphaF(col.alphaF() * 0.42)
        end = QColor(col)
        end.setAlphaF(0.0)
        g.setColorAt(0.0, col)
        g.setColorAt(0.48, mid)
        g.setColorAt(1.0, end)
        p.fillRect(QRectF(0, 0, w, h), QBrush(g))

    # 极淡的全局垂直景深渐变（顶微亮、底微稳）
    depth = QLinearGradient(0, 0, 0, h)
    if dark:
        depth.setColorAt(0.0, QColor(255, 255, 255, 8))
        depth.setColorAt(0.5, QColor(0, 0, 0, 0))
        depth.setColorAt(1.0, QColor(0, 0, 0, 26))
    else:
        depth.setColorAt(0.0, QColor(255, 255, 255, 42))
        depth.setColorAt(0.5, QColor(255, 255, 255, 0))
        depth.setColorAt(1.0, QColor(20, 22, 28, 10))
    p.fillRect(QRectF(0, 0, w, h), QBrush(depth))
    p.end()

    _AMBIENT_CACHE[cache_key] = pm
    while len(_AMBIENT_CACHE) > _AMBIENT_CACHE_MAX:
        _AMBIENT_CACHE.popitem(last=False)
    painter.drawPixmap(rf.topLeft(), pm)


def paint_glass_surface(
    painter: QPainter,
    rect: QRect | QRectF,
    dark: bool,
    *,
    radius: float = 12.0,
    fill_color=None,
    top_specular: bool = True,
    rim_width: float = 1.0,
    cursor_pos: QPoint | QPointF | None = None,
    accent_rgb: tuple[int, int, int] | None = None,
    backdrop_pix: QPixmap | None = None,
    elevated: bool = False,
    border_color=None,
    draw_border: bool = True,
) -> None:
    """绘制标准 Apple 液态玻璃表面：模糊折射贴图 + 垂直微渐变 + 镜面顶线 + 指针动态高光。"""
    rf = QRectF(rect)
    if rf.width() <= 1 or rf.height() <= 1:
        return

    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setRenderHint(QPainter.SmoothPixmapTransform)

    rad = max(0.0, min(float(radius), rf.width() * 0.5, rf.height() * 0.5))

    # 悬浮层微弥散投影
    if elevated and rad >= 0:
        for dy, spread, alpha in ((5.0, 4.0, 34 if dark else 18), (2.0, 2.0, 40 if dark else 22)):
            sr = rf.adjusted(-spread, -spread + dy, spread, spread + dy)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, alpha))
            painter.drawRoundedRect(sr, rad + spread * 0.6, rad + spread * 0.6)

    clip = QPainterPath()
    if rad > 0:
        clip.addRoundedRect(rf, rad, rad)
    else:
        clip.addRect(rf)

    painter.save()
    painter.setClipPath(clip)

    # 1. 真实背景模糊 + 边缘折射贴图
    if backdrop_pix is not None and not backdrop_pix.isNull():
        painter.drawPixmap(rf.toRect(), backdrop_pix)

    # 2. 半透明玻璃底色
    base_fill = parse_color(fill_color) if fill_color is not None else parse_color(
        _token_or(dark, "glass_panel", "rgba(255,255,255,0.68)", "rgba(30,29,33,0.62)")
    )
    painter.fillRect(rf, base_fill)

    # 3. 垂直厚度微渐变（上沿透亮、下沿微沉）
    sheen = QLinearGradient(rf.left(), rf.top(), rf.left(), rf.bottom())
    if dark:
        sheen.setColorAt(0.0, QColor(255, 255, 255, 24))
        sheen.setColorAt(0.28, QColor(255, 255, 255, 8))
        sheen.setColorAt(1.0, QColor(0, 0, 0, 22))
    else:
        sheen.setColorAt(0.0, QColor(255, 255, 255, 118))
        sheen.setColorAt(0.32, QColor(255, 255, 255, 38))
        sheen.setColorAt(1.0, QColor(20, 22, 28, 12))
    painter.fillRect(rf, QBrush(sheen))

    # 4. 鼠标跟随动态镜面高光（Pointer-Tracking Radial Glow）
    if cursor_pos is not None:
        cp = QPointF(cursor_pos)
        if rf.adjusted(-48, -48, 48, 48).contains(cp):
            glow_r = max(120.0, min(260.0, max(rf.width(), rf.height()) * 0.55))
            rg = QRadialGradient(cp, glow_r)
            if accent_rgb is not None:
                ar, ag, ab = accent_rgb
                core = QColor(255, 255, 255, 42 if dark else 88)
                mid = QColor(ar, ag, ab, 24 if dark else 22)
            else:
                core = QColor(255, 255, 255, 34 if dark else 78)
                mid = QColor(255, 255, 255, 12 if dark else 28)
            rg.setColorAt(0.0, core)
            rg.setColorAt(0.45, mid)
            rg.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.fillRect(rf, QBrush(rg))

    # 5. 顶部 1px 镜面高光线（Top Specular Hairline）
    if top_specular and rf.width() >= 12:
        inset = max(4.0, rad * 0.72)
        if rf.width() - inset * 2 > 4:
            spec_col = parse_color(
                _token_or(dark, "glass_specular", "rgba(255,255,255,0.88)", "rgba(255,255,255,0.28)")
            )
            spec_edge = QColor(spec_col)
            spec_edge.setAlpha(0)
            hg = QLinearGradient(rf.left() + inset, rf.top(), rf.right() - inset, rf.top())
            hg.setColorAt(0.0, spec_edge)
            hg.setColorAt(0.22, spec_col)
            hg.setColorAt(0.78, spec_col)
            hg.setColorAt(1.0, spec_edge)
            painter.setPen(QPen(QBrush(hg), 1.0))
            y_line = rf.top() + 0.75
            painter.drawLine(QPointF(rf.left() + inset, y_line), QPointF(rf.right() - inset, y_line))

    painter.restore()

    # 6. 内切折射描边（上亮下柔，指针靠近时局部提亮）
    if draw_border and rim_width > 0:
        br = rf.adjusted(rim_width * 0.5, rim_width * 0.5, -rim_width * 0.5, -rim_width * 0.5)
        if border_color is not None:
            bc = parse_color(border_color)
            painter.setPen(QPen(bc, rim_width))
        else:
            top_rim = parse_color(
                _token_or(dark, "glass_specular_soft", "rgba(255,255,255,0.62)", "rgba(255,255,255,0.18)")
            )
            bot_rim = parse_color(
                _token_or(dark, "glass_rim", "rgba(20,22,28,0.12)", "rgba(255,255,255,0.08)")
            )
            bg = QLinearGradient(br.left(), br.top(), br.right(), br.bottom())
            bg.setColorAt(0.0, top_rim)
            bg.setColorAt(0.5, bot_rim)
            bg.setColorAt(1.0, top_rim if dark else bot_rim)
            painter.setPen(QPen(QBrush(bg), rim_width))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(br, max(0.0, rad - 0.5), max(0.0, rad - 0.5))

        # 动态高光边缘（跟随光标的局部折射亮弧）
        if cursor_pos is not None:
            cp = QPointF(cursor_pos)
            if br.adjusted(-42, -42, 42, 42).contains(cp):
                rim_r = max(72.0, min(160.0, max(br.width(), br.height()) * 0.45))
                eg = QRadialGradient(cp, rim_r)
                if accent_rgb is not None:
                    ar, ag, ab = accent_rgb
                    eg.setColorAt(0.0, QColor(255, 255, 255, 210 if dark else 245))
                    eg.setColorAt(0.35, QColor(ar, ag, ab, 140 if dark else 120))
                else:
                    eg.setColorAt(0.0, QColor(255, 255, 255, 175 if dark else 225))
                    eg.setColorAt(0.45, QColor(255, 255, 255, 55 if dark else 90))
                eg.setColorAt(1.0, QColor(255, 255, 255, 0))
                painter.setPen(QPen(QBrush(eg), max(1.0, rim_width + 0.3)))
                painter.drawRoundedRect(br, max(0.0, rad - 0.5), max(0.0, rad - 0.5))

    painter.restore()


def apply_window_glass(widget: QWidget | None, dark: bool, *, backdrop: bool = False) -> bool:
    """在 Windows 11 原生平台启用沉浸暗黑标题栏、圆角与可选系统 Backdrop。"""
    if widget is None or sys.platform != "win32":
        return False
    qapp = QApplication.instance()
    if qapp is None or qapp.platformName().lower() != "windows":
        return False
    try:
        hwnd = int(widget.winId())
        if not hwnd:
            return False
        dwmapi = ctypes.windll.dwmapi
        dark_val = ctypes.c_int(1 if dark else 0)
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2
        corner = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner))
        if backdrop and sys.getwindowsversion().build >= 22000:
            # DWMWA_SYSTEMBACKDROP_TYPE = 38, DWMSBT_MAINWINDOW (Mica) = 2
            bt = ctypes.c_int(2)
            dwmapi.DwmSetWindowAttribute(hwnd, 38, ctypes.byref(bt), ctypes.sizeof(bt))
        return True
    except Exception:
        return False


class GlassPanel(QWidget):
    """通用交互式磨砂玻璃容器：支持光标追踪高光、镜面顶线与单向折射分隔边。"""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        role: str = "panel",
        borders: tuple[str, ...] = (),
        radius: float = 0.0,
        top_specular: bool = True,
        pointer_glow: bool = True,
    ):
        super().__init__(parent)
        self._role = role
        self._borders = tuple(borders)
        self._radius = float(radius)
        self._top_specular = bool(top_specular)
        self._pointer_glow = bool(pointer_glow)
        self._cursor_pos: QPointF | None = None
        self.setAttribute(Qt.WA_StyledBackground, False)
        if self._pointer_glow:
            self.setMouseTracking(True)

    def _is_dark(self) -> bool:
        try:
            win = self.window()
            t = getattr(win, "theme", None)
            if t in ("dark", "light"):
                return t == "dark"
        except Exception:
            pass
        try:
            from qfluentwidgets import isDarkTheme
            return bool(isDarkTheme())
        except Exception:
            return False

    def _role_fill(self, dark: bool) -> QColor:
        role_map = {
            "bar": ("glass_bar", "rgba(255,255,255,0.68)", "rgba(26,25,29,0.64)"),
            "panel": ("glass_panel", "rgba(255,255,255,0.58)", "rgba(24,24,28,0.56)"),
            "footer": ("glass_bar", "rgba(255,255,255,0.62)", "rgba(22,22,26,0.66)"),
            "header": ("glass_elevated", "rgba(255,255,255,0.78)", "rgba(34,33,38,0.72)"),
            "card": ("glass_card", "rgba(255,255,255,0.74)", "rgba(34,33,38,0.64)"),
        }
        tok_name, fl, fd = role_map.get(self._role, role_map["panel"])
        return parse_color(_token_or(dark, tok_name, fl, fd))

    def mouseMoveEvent(self, event):
        if self._pointer_glow:
            self._cursor_pos = event.position()
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._cursor_pos is not None:
            self._cursor_pos = None
            self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        dark = self._is_dark()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rf = QRectF(self.rect())
        if rf.width() <= 0 or rf.height() <= 0:
            return

        if self._radius > 0:
            paint_glass_surface(
                p,
                rf,
                dark,
                radius=self._radius,
                fill_color=self._role_fill(dark),
                top_specular=self._top_specular,
                cursor_pos=self._cursor_pos if self._pointer_glow else None,
                accent_rgb=CDST.accent_rgb(dark),
                draw_border=True,
            )
            return

        # 平面停靠条/栏：铺设半透明玻璃色 + 竖向光泽 + 顶部 1px 镜面高光 + 指针微光 + 单向折射边
        p.fillRect(rf, self._role_fill(dark))

        sheen = QLinearGradient(rf.left(), rf.top(), rf.left(), rf.bottom())
        if dark:
            sheen.setColorAt(0.0, QColor(255, 255, 255, 18))
            sheen.setColorAt(0.35, QColor(255, 255, 255, 5))
            sheen.setColorAt(1.0, QColor(0, 0, 0, 18))
        else:
            sheen.setColorAt(0.0, QColor(255, 255, 255, 92))
            sheen.setColorAt(0.4, QColor(255, 255, 255, 24))
            sheen.setColorAt(1.0, QColor(18, 22, 30, 8))
        p.fillRect(rf, QBrush(sheen))

        if self._pointer_glow and self._cursor_pos is not None:
            glow_r = max(110.0, min(220.0, max(rf.width(), rf.height()) * 0.45))
            rg = QRadialGradient(self._cursor_pos, glow_r)
            ar, ag, ab = CDST.accent_rgb(dark)
            rg.setColorAt(0.0, QColor(255, 255, 255, 26 if dark else 64))
            rg.setColorAt(0.48, QColor(ar, ag, ab, 16 if dark else 14))
            rg.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.fillRect(rf, QBrush(rg))

        if self._top_specular:
            spec = parse_color(
                _token_or(dark, "glass_specular_soft", "rgba(255,255,255,0.68)", "rgba(255,255,255,0.14)")
            )
            p.setPen(QPen(spec, 1.0))
            p.drawLine(QPointF(rf.left(), rf.top() + 0.5), QPointF(rf.right(), rf.top() + 0.5))

        rim = parse_color(_token_or(dark, "border", "rgba(20,24,32,0.14)", "rgba(255,255,255,0.13)"))
        p.setPen(QPen(rim, 1.0))
        if "top" in self._borders:
            p.drawLine(QPointF(rf.left(), rf.top() + 0.5), QPointF(rf.right(), rf.top() + 0.5))
        if "bottom" in self._borders:
            p.drawLine(QPointF(rf.left(), rf.bottom() - 0.5), QPointF(rf.right(), rf.bottom() - 0.5))
        if "left" in self._borders:
            p.drawLine(QPointF(rf.left() + 0.5, rf.top()), QPointF(rf.left() + 0.5, rf.bottom()))
        if "right" in self._borders:
            p.drawLine(QPointF(rf.right() - 0.5, rf.top()), QPointF(rf.right() - 0.5, rf.bottom()))
