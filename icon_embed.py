# -*- coding: utf-8 -*-
# 扫帚清扫图标（ImageGen 生成；白边 flood-fill 分离 + 完美圆角底重贴；透明角）
ICON_B64 = (
    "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"
)


_ICON_IMG_CACHE = None
_ICON_PIX_CACHE: dict[tuple[int, float, float], object] = {}
_APP_QICON_CACHE = None


def get_app_image():
    """解码并缓存 256×256 应用图标原图，全局只解码一次 Base64。"""
    global _ICON_IMG_CACHE
    if _ICON_IMG_CACHE is None:
        import base64
        from PySide6.QtGui import QImage
        try:
            _ICON_IMG_CACHE = QImage.fromData(base64.b64decode(ICON_B64), "PNG")
        except Exception:
            _ICON_IMG_CACHE = QImage()
    return _ICON_IMG_CACHE


def get_app_pixmap(size: int = 16, dpr: float = 1.0, radius_ratio: float = 0.22):
    """按物理像素与抗锯齿圆角遮罩渲染清晰图标，消除原图 1-bit 硬切圆角锯齿与小尺寸发虚。"""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QPainter, QPainterPath, QPixmap

    dpr_q = round(max(1.0, min(3.0, float(dpr))), 2)
    rad_q = round(max(0.0, min(0.5, float(radius_ratio))), 3)
    key = (int(size), dpr_q, rad_q)
    hit = _ICON_PIX_CACHE.get(key)
    if hit is not None:
        return hit

    px = max(1, int(round(size * dpr_q)))
    img = get_app_image()
    if img.isNull():
        pm = QPixmap(px, px)
        pm.fill(Qt.transparent)
        pm.setDevicePixelRatio(dpr_q)
        return pm

    # 稍内缩 2% 后做抗锯齿圆角裁剪，彻底包住并柔化原图外围 1-bit 锯齿边
    scaled = QPixmap.fromImage(img).scaled(px, px, Qt.KeepAspectRatio, Qt.SmoothTransformation)
    canvas = QPixmap(px, px)
    canvas.fill(Qt.transparent)
    p = QPainter(canvas)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    clip = QPainterPath()
    rad = px * rad_q
    clip.addRoundedRect(0.0, 0.0, float(px), float(px), rad, rad)
    p.setClipPath(clip)
    p.drawPixmap(0, 0, scaled)
    p.end()
    canvas.setDevicePixelRatio(dpr_q)
    if len(_ICON_PIX_CACHE) > 48:
        _ICON_PIX_CACHE.clear()
    _ICON_PIX_CACHE[key] = canvas
    return canvas


def get_app_icon():
    """返回含 16/20/24/32/48/64/128/256 多档抗锯齿清晰位图的窗口/任务栏 QIcon。"""
    global _APP_QICON_CACHE
    if _APP_QICON_CACHE is not None:
        return _APP_QICON_CACHE
    from PySide6.QtGui import QIcon
    icon = QIcon()
    for sz in (16, 20, 24, 32, 48, 64, 128, 256):
        pm = get_app_pixmap(size=sz, dpr=1.0, radius_ratio=0.22)
        if not pm.isNull():
            icon.addPixmap(pm)
    _APP_QICON_CACHE = icon
    return icon
