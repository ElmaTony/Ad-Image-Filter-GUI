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
import time
import weakref
from collections import OrderedDict
from functools import lru_cache

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QRegion,
)
from PySide6.QtWidgets import QApplication, QMenu, QWidget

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
_REFRACT_GRID_MAX = 6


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
    band = max(5.0, min(w, h) * 0.16)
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

    # 向形状内部折射采样（nx/ny 指向内部），消除越界硬拉丝并呈现真实的凸面玻璃棱镜折射感
    map_x = (xs - 0.5) + nx * profile * strength_px
    map_y = (ys - 0.5) + ny * profile * strength_px
    # 边缘微弱色散偏移（红光稍内收、蓝光稍外扩，在非截断区域柔和呈现棱镜质感）
    disp = np.clip(1.0 - dist_in / max(3.0, band * 0.45), 0.0, 1.0) * min(0.9, strength_px * 0.16)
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
                alpha_ch = rgba[:, :, 3]
                rgb = rgba[:, :, :3]
                # 越界截屏区域保留为 alpha=0：用有效画面边缘像素延拓填充，杜绝浅色玻璃边缘渗出纯黑脏晕
                if int(alpha_ch.min()) < 255:
                    ys_v, xs_v = np.nonzero(alpha_ch > 0)
                    if ys_v.size > 0:
                        y0, y1 = int(ys_v.min()), int(ys_v.max()) + 1
                        x0, x1 = int(xs_v.min()), int(xs_v.max()) + 1
                        if y0 > 0 or y1 < ph or x0 > 0 or x1 < pw:
                            rgb = cv2.copyMakeBorder(
                                rgb[y0:y1, x0:x1], y0, ph - y1, x0, pw - x1, cv2.BORDER_REPLICATE
                            )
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

                # 圆角边缘柱面折射 + 极克制的镜面色散（0.5× 半分辨率计算折射网格，降 75% 算力与缓存内存且边缘过渡更丝滑）
                if scaled_refract > 0.25 and pw >= 16 and ph >= 16:
                    rw = max(16, (pw + 1) // 2)
                    rh = max(16, (ph + 1) // 2)
                    half_scale = rw / float(pw)
                    half = cv2.resize(blurred_small, (rw, rh), interpolation=cv2.INTER_LINEAR)
                    rx, ry, gx, gy, bx, by = _build_refraction_maps(
                        rw, rh, scaled_cr * half_scale, scaled_refract * half_scale
                    )
                    out_r = cv2.remap(half[:, :, 0], rx, ry, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
                    out_g = cv2.remap(half[:, :, 1], gx, gy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
                    out_b = cv2.remap(half[:, :, 2], bx, by, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
                    out_half = np.stack((out_r, out_g, out_b), axis=-1)
                    out_rgb = cv2.resize(out_half, (pw, ph), interpolation=cv2.INTER_LINEAR)
                else:
                    out_rgb = cv2.resize(blurred_small, (pw, ph), interpolation=cv2.INTER_LINEAR)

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
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    # 保持完整矩形输出，将唯一一次抗锯齿圆角裁剪交由 paint_glass_surface 统一执行，消除二次圆角锯齿与 1px 偏移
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
    """安全截取宿主窗口中 target_rect 对应的底层渲染画面（防重入递归，越界时保持目标比例不拉伸）。"""
    if host is None or target_rect is None or target_rect.isEmpty():
        return QImage()
    if getattr(_CAPTURE_TLS, "active", False):
        return QImage()
    try:
        host_rect = host.rect()
        want = target_rect.adjusted(-margin, -margin, margin, margin)
        vis = want.intersected(host_rect)
        if vis.isEmpty() or want.width() <= 0 or want.height() <= 0:
            return QImage()
        dpr = max(1.0, min(3.0, float(host.devicePixelRatioF())))
        pw = max(1, int(round(want.width() * dpr)))
        ph = max(1, int(round(want.height() * dpr)))
        img = QImage(pw, ph, QImage.Format_ARGB32_Premultiplied)
        img.setDevicePixelRatio(dpr)
        img.fill(Qt.transparent)
        offset = QPoint(vis.left() - want.left(), vis.top() - want.top())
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
        host.render(img, offset, QRegion(vis))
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
    """绘制柔和多光源空间环境光网画布（固定低分辨率光网缓存 + 平滑拉伸，缩放 60fps 且显存降 98%）。"""
    rf = QRectF(rect)
    w, h = int(round(rf.width())), int(round(rf.height()))
    if w <= 0 or h <= 0:
        return

    pal_key = CDST.get_palette()
    cache_key = (bool(dark), pal_key, bool(translucent_for_dwm))
    pm = _AMBIENT_CACHE.get(cache_key)
    if pm is None:
        cw, ch = 360, 240
        pm = QPixmap(cw, ch)
        pm.fill(Qt.transparent)

        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        base_col = parse_color(CDST.c(dark, CDSTT.root_bg))
        if translucent_for_dwm:
            base_col.setAlphaF(0.76 if dark else 0.72)
        p.fillRect(QRectF(0, 0, cw, ch), base_col)

        # 四组柔和空间漫射光源，让上层磨砂玻璃呈现真实通透的冷暖色彩层次
        amb_a = parse_color(_token_or(dark, "ambient_a", "rgba(246,192,162,0.44)", "rgba(232,128,88,0.19)"))
        amb_b = parse_color(_token_or(dark, "ambient_b", "rgba(182,212,248,0.38)", "rgba(92,144,232,0.15)"))
        amb_c = parse_color(_token_or(dark, "ambient_c", "rgba(242,222,190,0.36)", "rgba(184,132,172,0.12)"))
        amb_d = QColor(
            (amb_b.red() + amb_c.red()) // 2,
            (amb_b.green() + amb_c.green()) // 2,
            (amb_b.blue() + amb_c.blue()) // 2,
            int(round(amb_c.alpha() * 0.78)),
        )

        spots = (
            (cw * 0.13, ch * 0.07, max(cw, ch) * 0.64, amb_a),
            (cw * 0.89, ch * 0.18, max(cw, ch) * 0.58, amb_b),
            (cw * 0.18, ch * 0.90, max(cw, ch) * 0.54, amb_d),
            (cw * 0.72, ch * 0.94, max(cw, ch) * 0.66, amb_c),
        )
        for cx, cy, rad, col in spots:
            g = QRadialGradient(QPointF(cx, cy), rad)
            mid = QColor(col)
            mid.setAlphaF(col.alphaF() * 0.44)
            end = QColor(col)
            end.setAlphaF(0.0)
            g.setColorAt(0.0, col)
            g.setColorAt(0.46, mid)
            g.setColorAt(1.0, end)
            p.fillRect(QRectF(0, 0, cw, ch), QBrush(g))

        # 轻度顶部天光过渡，浅色模式不叠脏暗底角，保持通透清爽画布
        depth = QLinearGradient(0, 0, 0, ch)
        if dark:
            depth.setColorAt(0.0, QColor(255, 255, 255, 8))
            depth.setColorAt(0.32, QColor(255, 255, 255, 2))
            depth.setColorAt(1.0, QColor(0, 0, 0, 14))
        else:
            depth.setColorAt(0.0, QColor(255, 255, 255, 48))
            depth.setColorAt(0.42, QColor(255, 255, 255, 10))
            depth.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillRect(QRectF(0, 0, cw, ch), QBrush(depth))
        p.end()

        _AMBIENT_CACHE[cache_key] = pm
        while len(_AMBIENT_CACHE) > _AMBIENT_CACHE_MAX:
            _AMBIENT_CACHE.popitem(last=False)
    else:
        _AMBIENT_CACHE.move_to_end(cache_key)

    painter.save()
    painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
    painter.drawPixmap(rf, pm, QRectF(0, 0, pm.width(), pm.height()))
    painter.restore()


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
    inset: float = 0.0,
    glow_alpha: float = 1.0,
) -> None:
    """绘制标准 Apple 液态玻璃表面：模糊折射贴图 + 垂直微渐变 + 镜面顶线 + 指针动态高光。"""
    rf = QRectF(rect)
    if inset > 0:
        rf = rf.adjusted(float(inset), float(inset), -float(inset), -float(inset))
    if rf.width() <= 1 or rf.height() <= 1:
        return

    painter.save()
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setRenderHint(QPainter.SmoothPixmapTransform)

    rad = max(0.0, min(float(radius), rf.width() * 0.5, rf.height() * 0.5))
    g_alpha = max(0.0, min(1.0, float(glow_alpha)))

    # 悬浮层四层柔和极轻扩散微影（避免两层生硬脏灰投影）
    if elevated and rad >= 0:
        shadow_steps = (
            ((6.0, 6.0, 10), (4.0, 4.0, 8), (2.5, 2.5, 6), (1.0, 1.0, 4))
            if dark
            else ((5.5, 6.0, 8), (3.5, 4.0, 6), (2.0, 2.5, 4), (1.0, 1.0, 2))
        )
        painter.setPen(Qt.NoPen)
        for dy, spread, alpha in shadow_steps:
            sr = rf.adjusted(-spread, -spread + dy, spread, spread + dy)
            painter.setBrush(QColor(0, 0, 0, alpha))
            painter.drawRoundedRect(sr, rad + spread * 0.55, rad + spread * 0.55)

    clip = QPainterPath()
    if rad > 0:
        clip.addRoundedRect(rf, rad, rad)
    else:
        clip.addRect(rf)

    painter.save()
    painter.setClipPath(clip)

    has_backdrop = backdrop_pix is not None and not backdrop_pix.isNull()
    # 1. 真实背景模糊 + 边缘折射贴图（浮点矩形精确对齐，零 1px 偏移）
    if has_backdrop:
        painter.drawPixmap(rf, backdrop_pix, QRectF(backdrop_pix.rect()))
    else:
        # 2. 降级半透明玻璃底色
        base_fill = parse_color(fill_color) if fill_color is not None else parse_color(
            _token_or(dark, "glass_panel", "rgba(255,255,255,0.68)", "rgba(30,29,33,0.62)")
        )
        painter.fillRect(rf, base_fill)

    # 3. 光学垂直厚度微渐变（上沿微亮、浅色底部不发脏）
    sheen = QLinearGradient(rf.left(), rf.top(), rf.left(), rf.bottom())
    if has_backdrop:
        if dark:
            sheen.setColorAt(0.0, QColor(255, 255, 255, 14))
            sheen.setColorAt(0.32, QColor(255, 255, 255, 4))
            sheen.setColorAt(1.0, QColor(0, 0, 0, 8))
        else:
            sheen.setColorAt(0.0, QColor(255, 255, 255, 52))
            sheen.setColorAt(0.38, QColor(255, 255, 255, 16))
            sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
    else:
        if dark:
            sheen.setColorAt(0.0, QColor(255, 255, 255, 16))
            sheen.setColorAt(0.30, QColor(255, 255, 255, 5))
            sheen.setColorAt(1.0, QColor(0, 0, 0, 10))
        else:
            sheen.setColorAt(0.0, QColor(255, 255, 255, 68))
            sheen.setColorAt(0.38, QColor(255, 255, 255, 20))
            sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
    painter.fillRect(rf, QBrush(sheen))

    # 4. 鼠标跟随动态镜面高光（Pointer-Tracking Radial Glow）
    if cursor_pos is not None and g_alpha > 0.01:
        cp = QPointF(cursor_pos)
        if rf.adjusted(-48, -48, 48, 48).contains(cp):
            glow_r = max(120.0, min(260.0, max(rf.width(), rf.height()) * 0.55))
            rg = QRadialGradient(cp, glow_r)
            if accent_rgb is not None:
                ar, ag, ab = accent_rgb
                core = QColor(255, 255, 255, int(round((44 if dark else 76) * g_alpha)))
                mid = QColor(ar, ag, ab, int(round((26 if dark else 34) * g_alpha)))
            else:
                core = QColor(255, 255, 255, int(round((36 if dark else 72) * g_alpha)))
                mid = QColor(255, 255, 255, int(round((14 if dark else 26) * g_alpha)))
            rg.setColorAt(0.0, core)
            rg.setColorAt(0.45, mid)
            rg.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.fillRect(rf, QBrush(rg))

    # 5. 顶部 1px 细腻镜面高光线（克制柔和，不与边框接缝打架）
    if top_specular and rf.width() >= 20:
        inset_sp = max(8.0, rad + 4.0)
        if rf.width() - inset_sp * 2 > 8:
            spec_col = parse_color(
                _token_or(dark, "glass_specular", "rgba(255,255,255,0.68)", "rgba(255,255,255,0.18)")
            )
            spec_col.setAlpha(min(spec_col.alpha(), 145 if not dark else 46))
            spec_edge = QColor(spec_col)
            spec_edge.setAlpha(0)
            hg = QLinearGradient(rf.left() + inset_sp, rf.top(), rf.right() - inset_sp, rf.top())
            hg.setColorAt(0.0, spec_edge)
            hg.setColorAt(0.26, spec_col)
            hg.setColorAt(0.74, spec_col)
            hg.setColorAt(1.0, spec_edge)
            painter.setPen(QPen(QBrush(hg), 1.0))
            y_line = rf.top() + 1.5
            painter.drawLine(QPointF(rf.left() + inset_sp, y_line), QPointF(rf.right() - inset_sp, y_line))

    painter.restore()

    # 6. 单层抗锯齿平滑描边（统一色泽避免圆角接缝裂口与毛边）
    if draw_border and rim_width > 0:
        br = rf.adjusted(0.5, 0.5, -0.5, -0.5)
        if border_color is not None:
            bc = parse_color(border_color)
        else:
            bc = parse_color(
                _token_or(dark, "glass_rim", "rgba(28,24,20,0.10)", "rgba(255,250,245,0.10)")
            )
        painter.setPen(QPen(bc, rim_width))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(br, max(0.0, rad - 0.5), max(0.0, rad - 0.5))

        # 动态高光边缘（跟随光标的局部柔和亮弧）
        if cursor_pos is not None and g_alpha > 0.01:
            cp = QPointF(cursor_pos)
            if br.adjusted(-42, -42, 42, 42).contains(cp):
                rim_r = max(72.0, min(160.0, max(br.width(), br.height()) * 0.45))
                eg = QRadialGradient(cp, rim_r)
                if accent_rgb is not None:
                    ar, ag, ab = accent_rgb
                    eg.setColorAt(0.0, QColor(255, 255, 255, int(round((140 if dark else 170) * g_alpha))))
                    eg.setColorAt(0.38, QColor(ar, ag, ab, int(round((105 if dark else 88) * g_alpha))))
                else:
                    eg.setColorAt(0.0, QColor(255, 255, 255, int(round((110 if dark else 145) * g_alpha))))
                    eg.setColorAt(0.45, QColor(255, 255, 255, int(round((40 if dark else 64) * g_alpha))))
                eg.setColorAt(1.0, QColor(255, 255, 255, 0))
                painter.setPen(QPen(QBrush(eg), max(1.0, rim_width)))
                painter.drawRoundedRect(br, max(0.0, rad - 0.5), max(0.0, rad - 0.5))

    painter.restore()


def apply_window_glass(widget: QWidget | None, dark: bool, *, backdrop: bool = False) -> bool:
    """在 Windows 11 原生平台启用沉浸暗黑标题栏、圆角与可选系统 Backdrop。"""
    if widget is None or sys.platform != "win32":
        return False
    qapp = QApplication.instance()
    if qapp is None or qapp.platformName().lower() != "windows":
        return False
    # 透明圆角无边框窗口跳过 DWM 圆角与 Mica 设置，避免系统外框与 Qt 透明圆角裁剪冲突产生白边
    try:
        if widget.testAttribute(Qt.WA_TranslucentBackground):
            return False
    except RuntimeError:
        return False
    try:
        from ctypes import wintypes
        hwnd = int(widget.winId())
        if not hwnd:
            return False
        dwmapi = ctypes.windll.dwmapi
        set_attr = dwmapi.DwmSetWindowAttribute
        set_attr.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        set_attr.restype = ctypes.c_long
        win_build = getattr(sys.getwindowsversion(), "build", 0)
        dark_val = ctypes.c_int(1 if dark else 0)
        hr = set_attr(wintypes.HWND(hwnd), 20, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
        if hr != 0 and win_build < 19041:
            set_attr(wintypes.HWND(hwnd), 19, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
        # DWMWA_WINDOW_CORNER_PREFERENCE = 33, DWMWCP_ROUND = 2（Win11 21H2+）
        if win_build >= 22000:
            corner = ctypes.c_int(2)
            set_attr(wintypes.HWND(hwnd), 33, ctypes.byref(corner), ctypes.sizeof(corner))
        # DWMWA_SYSTEMBACKDROP_TYPE = 38 仅 Win11 22H2 (Build 22621+) 支持
        if win_build >= 22621:
            bt = ctypes.c_int(2 if backdrop else 1)  # 2=Mica, 1=None
            set_attr(wintypes.HWND(hwnd), 38, ctypes.byref(bt), ctypes.sizeof(bt))
        return True
    except Exception:
        return False


def set_primary_button_icon_colors(btn: QWidget | None, fg_hex: str, disabled_hex: str) -> None:
    """设置主按钮启用/禁用态图标色动态属性，确保深浅主题与色盘下图标与文字色完全一致。"""
    if btn is None:
        return
    try:
        btn.setProperty("adIconColor", str(fg_hex or ""))
        btn.setProperty("adDisabledIconColor", str(disabled_hex or ""))
        btn.update()
    except RuntimeError:
        pass


def patch_qfluent_primary_button_icon() -> None:
    """幂等修补 PrimaryPushButton._drawIcon，避免深色主题画纯黑图标、浅色禁用态画纯白隐形图标。"""
    try:
        from PySide6.QtGui import QIcon
        from qfluentwidgets import PrimaryPushButton, PushButton
        from qfluentwidgets.common.icon import FluentIconBase
    except Exception:
        return
    if getattr(PrimaryPushButton, "_adfilter_icon_patched", False):
        return
    orig_draw = PrimaryPushButton._drawIcon
    _tinted_cache: "OrderedDict[tuple, QIcon]" = OrderedDict()

    def _safe_draw_icon(self, icon, painter, rect, state=QIcon.Off):
        if isinstance(icon, FluentIconBase):
            prop_name = "adIconColor" if self.isEnabled() else "adDisabledIconColor"
            raw_col = self.property(prop_name)
            if raw_col:
                col = parse_color(raw_col)
                if col.isValid():
                    ckey = (type(icon), getattr(icon, "value", id(icon)), col.rgba())
                    tinted = _tinted_cache.get(ckey)
                    if tinted is None:
                        tinted = icon.icon(color=col)
                        _tinted_cache[ckey] = tinted
                        if len(_tinted_cache) > 64:
                            _tinted_cache.popitem(last=False)
                    else:
                        _tinted_cache.move_to_end(ckey)
                    PushButton._drawIcon(self, tinted, painter, rect, state)
                    return
        orig_draw(self, icon, painter, rect, state)

    PrimaryPushButton._drawIcon = _safe_draw_icon
    PrimaryPushButton._adfilter_icon_patched = True


def patch_qfluent_stylesheet_manager() -> None:
    """幂等修补 qfluentwidgets 的 StyleSheetManager 与 PrimaryPushButton 图标着色：
    1) 展平 StyleSheetCompose，根治反复 setThemeColor/setTheme 时的无限嵌套与栈溢出崩溃；
    2) destroyed 回调改用 weakref，根治已关闭弹窗/窗口控件无法释放的强引用泄漏；
    3) 支持主按钮按文字色渲染图标，根治深色黑图标配白字与浅色禁用态图标隐形。
    """
    patch_qfluent_primary_button_icon()
    try:
        from qfluentwidgets.common import style_sheet as _ss
    except Exception:
        return
    if getattr(_ss.StyleSheetManager, "_adfilter_patched", False):
        return

    Compose = _ss.StyleSheetCompose
    SSFile = _ss.StyleSheetFile
    Custom = _ss.CustomStyleSheet
    CustomWatcher = _ss.CustomStyleSheetWatcher
    DirtyWatcher = _ss.DirtyStyleSheetWatcher

    def _flatten(src):
        out = []
        if isinstance(src, Compose):
            for item in getattr(src, "sources", ()):
                out.extend(_flatten(item))
        elif src is not None and not isinstance(src, Custom):
            out.append(src)
        return out

    def _dedup(items):
        res = []
        for it in items:
            if not any(it is old or (type(it) is type(old) and getattr(it, "filePath", None) is not None and it.filePath == old.filePath) for old in res):
                res.append(it)
        return res

    def _safe_register(self, source, widget, reset=True):
        if isinstance(source, str):
            source = SSFile(source)
        try:
            existing = self.widgets.get(widget)
        except RuntimeError:
            return
        if existing is not None and source is existing:
            return
        if existing is None:
            wref = weakref.ref(widget)
            def _on_destroyed(_obj=None, _mgr=self, _ref=wref):
                w = _ref()
                if w is not None:
                    try:
                        _mgr.widgets.pop(w, None)
                    except (RuntimeError, KeyError, TypeError):
                        pass
                else:
                    # 弱引用已被回收时顺手清理残留的已销毁控件键，防止字典缓慢膨胀
                    stale = []
                    for k in list(_mgr.widgets.keys()):
                        try:
                            _ = k.objectName()
                        except RuntimeError:
                            stale.append(k)
                    for k in stale:
                        _mgr.widgets.pop(k, None)
            try:
                widget.destroyed.connect(_on_destroyed)
                widget.installEventFilter(CustomWatcher(widget))
                widget.installEventFilter(DirtyWatcher(widget))
            except RuntimeError:
                return
            self.widgets[widget] = Compose(_dedup(_flatten(source)) + [Custom(widget)])
            return
        base = [] if reset else _flatten(existing)
        merged = _dedup(base + _flatten(source))
        self.widgets[widget] = Compose(merged + [Custom(widget)])

    def _safe_deregister(self, widget):
        try:
            self.widgets.pop(widget, None)
        except (RuntimeError, KeyError, TypeError):
            pass

    _ss.StyleSheetManager.register = _safe_register
    _ss.StyleSheetManager.deregister = _safe_deregister
    _ss.StyleSheetManager._adfilter_patched = True


def deregister_qfluent_tree(root: QWidget | None) -> None:
    """安全注销宿主窗口及其全部子控件在 qfluentwidgets 样式表管理器中的登记。"""
    if root is None:
        return
    try:
        from qfluentwidgets.common import style_sheet as _ss
        mgr = _ss.styleSheetManager
    except Exception:
        return
    try:
        children = list(root.findChildren(QWidget))
    except RuntimeError:
        children = []
    for w in [root] + children:
        try:
            mgr.deregister(w)
        except (RuntimeError, KeyError, TypeError):
            continue


def glass_tooltip_qss(dark: bool) -> str:
    """生成统一玻璃风格 QToolTip QSS，消除 Windows 原生亮黄/尖角悬浮提示违和感。"""
    bg = _token_or(dark, "glass_elevated", "rgba(255,255,255,0.96)", "rgba(32,31,38,0.96)")
    bdr = _token_or(dark, "border_strong", "rgba(28,24,20,0.16)", "rgba(255,255,255,0.18)")
    txt = _token_or(dark, "text", "#1D1B18", "#F4F2EE")
    return (
        f"QToolTip {{ background: {bg}; color: {txt};"
        f" border: 1px solid {bdr}; border-radius: 6px;"
        f" padding: 4px 8px; font-family: 'Microsoft YaHei UI'; font-size: 12px; }}"
    )


def glass_menu_qss(dark: bool) -> str:
    """生成统一风格 QMenu QSS（四边单色描边避免圆角接缝毛边），适配全部右键与下拉菜单。"""
    bg = _token_or(dark, "glass_elevated", "rgba(255,255,255,0.96)", "rgba(36,35,41,0.94)")
    bdr = _token_or(dark, "border", "rgba(28,24,20,0.12)", "rgba(255,255,255,0.12)")
    bdr_soft = _token_or(dark, "border_soft", "rgba(28,24,20,0.07)", "rgba(255,255,255,0.08)")
    txt = _token_or(dark, "text", "#1D1B18", "#F4F2EE")
    txt_dis = _token_or(dark, "text_3", "#6B655D", "#958E86")
    sel_bg = _token_or(dark, "clay_fill", "rgba(184,74,36,0.10)", "rgba(224,116,76,0.18)")
    accent = _token_or(dark, "clay", "#B84A24", "#E0744C")
    return (
        f"QMenu {{ background: {bg};"
        f" border: 1px solid {bdr};"
        f" border-radius: 10px; padding: 5px; color: {txt};"
        f" font-family: 'Microsoft YaHei UI'; font-size: 12px; }}"
        f"QMenu::item {{ padding: 6px 22px 6px 12px; border-radius: 6px; margin: 1px 0; background: transparent; }}"
        f"QMenu::item:selected {{ background: {sel_bg}; color: {accent}; }}"
        f"QMenu::item:disabled {{ color: {txt_dis}; background: transparent; }}"
        f"QMenu::separator {{ height: 1px; background: {bdr_soft}; margin: 4px 8px; }}"
        f"QMenu::indicator {{ width: 14px; height: 14px; margin-left: 4px; }}"
        f"QMenu::right-arrow {{ width: 10px; height: 10px; margin-right: 6px; }}"
    )


def create_glass_menu(parent: QWidget | None, dark: bool, *, menu_cls=None) -> QMenu:
    """创建透明圆角无系统黑角边框的液态玻璃上下文菜单。"""
    cls = menu_cls if menu_cls is not None else QMenu
    menu = cls(parent)
    menu.setWindowFlags(menu.windowFlags() | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
    menu.setAttribute(Qt.WA_TranslucentBackground, True)
    menu.setStyleSheet(glass_menu_qss(dark))
    return menu


class GlassPointerTracker(QObject):
    """全局轻量光标高光追踪器：穿透子控件把鼠标位置实时同步给宿主窗口下所有 GlassPanel。"""

    def __init__(self, window: QWidget):
        super().__init__(window)
        self._window = window
        self._last_emit = 0.0
        self._installed = False
        self._panels: "weakref.WeakSet[GlassPanel]" = weakref.WeakSet()
        self._cache_scanned = False
        self._rebuild_panel_cache()
        qapp = QApplication.instance()
        if qapp is not None:
            qapp.installEventFilter(self)
            self._installed = True
        window.destroyed.connect(self.uninstall)

    def register_panel(self, panel: "GlassPanel") -> None:
        if panel is not None and getattr(panel, "_pointer_glow", False):
            self._panels.add(panel)
            self._cache_scanned = True

    def _rebuild_panel_cache(self) -> list["GlassPanel"]:
        win = self._window
        if win is None:
            return []
        try:
            found = win.findChildren(GlassPanel)
        except RuntimeError:
            return []
        alive = []
        for panel in found:
            try:
                if panel._pointer_glow:
                    self._panels.add(panel)
                    alive.append(panel)
            except RuntimeError:
                continue
        self._cache_scanned = True
        return alive

    def _get_panels(self) -> list["GlassPanel"]:
        panels = list(self._panels)
        if not panels and not self._cache_scanned:
            return self._rebuild_panel_cache()
        return panels

    def uninstall(self, *_args):
        if self._installed:
            qapp = QApplication.instance()
            if qapp is not None:
                try:
                    qapp.removeEventFilter(self)
                except RuntimeError:
                    pass
            self._installed = False
        self._panels.clear()
        self._window = None

    def _clear_all(self):
        for panel in self._get_panels():
            try:
                if panel._pointer_glow:
                    panel.set_pointer_pos(None)
            except RuntimeError:
                continue

    def _dispatch_global(self, global_pt: QPointF):
        win = self._window
        if win is None:
            return
        try:
            if not win.isVisible() or win.isMinimized():
                return
        except RuntimeError:
            return
        panels = self._get_panels()
        if not panels:
            panels = self._rebuild_panel_cache()
        gp = global_pt.toPoint()
        for panel in panels:
            try:
                if not panel._pointer_glow or not panel.isVisible():
                    continue
                local = panel.mapFromGlobal(gp)
                if panel.rect().adjusted(-48, -48, 48, 48).contains(local):
                    panel.set_pointer_pos(QPointF(local))
                else:
                    panel.set_pointer_pos(None)
            except RuntimeError:
                continue

    def eventFilter(self, watched, event):
        etype = event.type()
        if etype == QEvent.MouseMove:
            win = self._window
            if win is None:
                return False
            if isinstance(watched, QWidget):
                try:
                    if win.isMinimized():
                        return False
                    # 鼠标移入弹出菜单或其他独立顶层窗口时主动清除主窗高光，杜绝悬停卡死
                    if watched.window() is not win:
                        self._clear_all()
                        return False
                except RuntimeError:
                    return False
                now = time.monotonic()
                if now - self._last_emit >= 0.032:
                    self._last_emit = now
                    try:
                        gp = event.globalPosition()
                        if not win.frameGeometry().adjusted(-8, -8, 8, 8).contains(gp.toPoint()):
                            self._clear_all()
                        else:
                            self._dispatch_global(gp)
                    except Exception:
                        pass
        elif etype == QEvent.ApplicationDeactivate:
            self._clear_all()
        elif etype in (QEvent.Leave, QEvent.WindowDeactivate, QEvent.WindowBlocked):
            if watched is self._window:
                self._clear_all()
        return False


def install_pointer_tracker(window: QWidget) -> GlassPointerTracker:
    """为指定主窗口安装全局光标动态高光追踪器（随窗口销毁自动卸载）。"""
    return GlassPointerTracker(window)


class GlassPanel(QWidget):
    """通用交互式磨砂玻璃容器：支持跨子控件光标追踪高光、平滑淡入淡出、镜面顶线与双层折射分隔边。"""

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
        self._glow_alpha = 0.0
        self._glow_target = 0.0
        self._glow_timer = QTimer(self)
        self._glow_timer.setInterval(33)
        self._glow_timer.timeout.connect(self._tick_glow)
        self.setAttribute(Qt.WA_StyledBackground, False)
        if self._pointer_glow:
            self.setMouseTracking(True)
            self._register_to_tracker()

    def _register_to_tracker(self):
        if not self._pointer_glow:
            return
        try:
            win = self.window()
            tracker = getattr(win, "_glass_tracker", None) if win is not None else None
            if tracker is not None and hasattr(tracker, "register_panel"):
                tracker.register_panel(self)
        except RuntimeError:
            pass

    def _glow_dirty_rect(self, pos: QPointF | None) -> QRect:
        if pos is None or self.width() <= 0 or self.height() <= 0:
            return self.rect()
        if self._radius > 0:
            r = int(max(120.0, min(260.0, max(self.width(), self.height()) * 0.55))) + 12
        else:
            r = int(max(110.0, min(220.0, max(self.width(), self.height()) * 0.45))) + 10
        return QRect(int(pos.x()) - r, int(pos.y()) - r, r * 2, r * 2).intersected(self.rect())

    def showEvent(self, event):
        super().showEvent(event)
        self._register_to_tracker()

    def hideEvent(self, event):
        if self._glow_timer.isActive():
            self._glow_timer.stop()
        self._glow_alpha = 0.0
        self._glow_target = 0.0
        self._cursor_pos = None
        super().hideEvent(event)

    def changeEvent(self, event):
        if event.type() == QEvent.ParentChange:
            self._register_to_tracker()
        super().changeEvent(event)

    def _tick_glow(self):
        old_pos = self._cursor_pos
        diff = self._glow_target - self._glow_alpha
        if abs(diff) <= 0.04:
            self._glow_alpha = self._glow_target
            self._glow_timer.stop()
            if self._glow_alpha <= 0.0:
                self._cursor_pos = None
        else:
            self._glow_alpha += diff * 0.30
        if self._radius > 0:
            self.update()
        else:
            self.update(self._glow_dirty_rect(old_pos))

    def set_pointer_pos(self, pos: QPointF | None):
        """外部追踪器或自身鼠标事件更新光标坐标，带平滑淡入/淡出与局部脏区重绘。"""
        if not self._pointer_glow:
            return
        if pos is None:
            if self._glow_target == 0.0 and self._cursor_pos is None:
                return
            self._glow_target = 0.0
            if not self._glow_timer.isActive():
                self._glow_timer.start()
        else:
            pt = QPointF(pos)
            old_pos = self._cursor_pos
            if old_pos is not None and abs(old_pos.x() - pt.x()) < 2.5 and abs(old_pos.y() - pt.y()) < 2.5 and self._glow_target >= 1.0:
                return
            changed = (old_pos != pt) or (self._glow_target < 1.0)
            self._cursor_pos = pt
            self._glow_target = 1.0
            if changed:
                if self._glow_alpha < 1.0 and not self._glow_timer.isActive():
                    self._glow_timer.start()
                if self._radius > 0:
                    self.update()
                else:
                    dirty = self._glow_dirty_rect(pt)
                    if old_pos is not None:
                        dirty = dirty.united(self._glow_dirty_rect(old_pos))
                    self.update(dirty)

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
            self.set_pointer_pos(event.position())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._pointer_glow:
            # 与 GlassPointerTracker._dispatch_global 统一 48px 邻近区判断，消除边界来回闪跳
            try:
                local = self.mapFromGlobal(QCursor.pos())
                if self.rect().adjusted(-48, -48, 48, 48).contains(local):
                    super().leaveEvent(event)
                    return
            except RuntimeError:
                pass
            self.set_pointer_pos(None)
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
                glow_alpha=self._glow_alpha,
            )
            return

        # 平面停靠条/栏：铺设通透底色 + 轻柔竖向光泽 + 指针微光 + 单层 1px 利落发丝边
        p.fillRect(rf, self._role_fill(dark))

        sheen = QLinearGradient(rf.left(), rf.top(), rf.left(), rf.bottom())
        if dark:
            sheen.setColorAt(0.0, QColor(255, 255, 255, 10))
            sheen.setColorAt(0.45, QColor(255, 255, 255, 2))
            sheen.setColorAt(1.0, QColor(0, 0, 0, 8))
        else:
            sheen.setColorAt(0.0, QColor(255, 255, 255, 42))
            sheen.setColorAt(0.55, QColor(255, 255, 255, 10))
            sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillRect(rf, QBrush(sheen))

        if self._pointer_glow and self._cursor_pos is not None and self._glow_alpha > 0.01:
            ga = self._glow_alpha
            glow_r = max(110.0, min(220.0, max(rf.width(), rf.height()) * 0.45))
            rg = QRadialGradient(self._cursor_pos, glow_r)
            ar, ag, ab = CDST.accent_rgb(dark)
            rg.setColorAt(0.0, QColor(255, 255, 255, int(round((22 if dark else 40) * ga))))
            rg.setColorAt(0.48, QColor(ar, ag, ab, int(round((14 if dark else 19) * ga))))
            rg.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.fillRect(rf, QBrush(rg))

        if self._top_specular and rf.width() >= 24:
            spec_col = parse_color(
                _token_or(dark, "glass_specular_soft", "rgba(255,255,255,0.48)", "rgba(255,255,255,0.12)")
            )
            spec_edge = QColor(spec_col)
            spec_edge.setAlpha(0)
            y_sp = rf.top() + (1.5 if "top" in self._borders else 0.5)
            hg = QLinearGradient(rf.left() + 12.0, y_sp, rf.right() - 12.0, y_sp)
            hg.setColorAt(0.0, spec_edge)
            hg.setColorAt(0.22, spec_col)
            hg.setColorAt(0.78, spec_col)
            hg.setColorAt(1.0, spec_edge)
            p.setPen(QPen(QBrush(hg), 1.0))
            p.drawLine(QPointF(rf.left() + 12.0, y_sp), QPointF(rf.right() - 12.0, y_sp))

        rim = parse_color(_token_or(dark, "border", "rgba(28,24,20,0.11)", "rgba(255,250,245,0.11)"))
        p.setPen(QPen(rim, 1.0))
        if "top" in self._borders:
            p.drawLine(QPointF(rf.left(), rf.top() + 0.5), QPointF(rf.right(), rf.top() + 0.5))
        if "bottom" in self._borders:
            p.drawLine(QPointF(rf.left(), rf.bottom() - 0.5), QPointF(rf.right(), rf.bottom() - 0.5))
        if "left" in self._borders:
            p.drawLine(QPointF(rf.left() + 0.5, rf.top()), QPointF(rf.left() + 0.5, rf.bottom()))
        if "right" in self._borders:
            p.drawLine(QPointF(rf.right() - 0.5, rf.top()), QPointF(rf.right() - 0.5, rf.bottom()))
