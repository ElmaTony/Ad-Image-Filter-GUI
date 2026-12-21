# -*- coding: utf-8 -*-
"""统一多主题与 Apple 光学玻璃视觉令牌引擎（单一真源）。

内置 4 套精选液态玻璃主题（默认：液态暖瓷 `atelier`），每套均含浅/深双外观、
环境漫射光网色阶、光学折射描边与完整语义色阶，并定义三档卡片网格密度（默认：紧凑 `compact`）。
"""
from PySide6.QtCore import QEasingCurve


def _t(light, dark):
    """构造「浅/深」双取值令牌，通过 c(dark, token) 取值。"""
    return {"light": light, "dark": dark}


def _rgba(rgb, alpha):
    r, g, b = rgb
    return f"rgba({r},{g},{b},{alpha})"


# ============================================================ 4 套内置液态玻璃主题色盘
PALETTE_ORDER = ("atelier", "slate", "sage", "obsidian")

PALETTES = {
    "atelier": {
        "name": "液态暖瓷",
        "desc": "温润云白 / 深空暖曜石 + 陶土珊瑚微光，通透温雅",
        "accent_rgb": {"light": (200, 90, 52), "dark": (232, 128, 88)},
        "brand_hex": "#C85A34",
        "clay_hex": "#E88058",
        "clay_hover": _t("#AE4926", "#F19A78"),
        "root_bg": _t("#F2EFEA", "#131214"),
        "surface0": _t("#FCFAF7", "#1B1A1D"),
        "surface1": _t("#F2EFEA", "#131214"),
        "surface2": _t("#FFFFFF", "#232125"),
        "surface3": _t("#F7F4EF", "#2A282D"),
        "text": _t("#1D1B18", "#F5F2EE"),
        "text_2": _t("#5E5850", "#B0A9A0"),
        "text_3": _t("#827B72", "#8B847B"),
        "text_on_clay": _t("#FFFFFF", "#FFFFFF"),
        "border": _t("rgba(34,28,22,0.12)", "rgba(255,250,245,0.12)"),
        "border_strong": _t("rgba(34,28,22,0.22)", "rgba(255,250,245,0.24)"),
        "border_soft": _t("rgba(34,28,22,0.07)", "rgba(255,250,245,0.07)"),
        "clay": _t("#C85A34", "#E88058"),
        "muted": _t("#EAE5DD", "#282529"),
        "hover": _t("rgba(29,27,24,0.055)", "rgba(255,255,255,0.08)"),
        "seg_track": _t("rgba(29,27,24,0.068)", "rgba(255,255,255,0.085)"),
        "seg_pill": _t("rgba(255,255,255,0.92)", "rgba(58,54,58,0.86)"),
        "ok": _t("#248A5A", "#4ADE9B"),
        "warn": _t("#B27214", "#F2BD57"),
        "danger": _t("#C9342C", "#F46E66"),
        "info": _t("#2563B8", "#79AEFA"),
        # Apple 光学玻璃与环境漫射光令牌
        "glass_bar": _t("rgba(253,251,247,0.72)", "rgba(26,24,28,0.68)"),
        "glass_panel": _t("rgba(253,251,248,0.62)", "rgba(24,22,26,0.58)"),
        "glass_card": _t("rgba(255,255,255,0.76)", "rgba(38,35,39,0.66)"),
        "glass_elevated": _t("rgba(255,254,252,0.82)", "rgba(36,33,38,0.76)"),
        "glass_specular": _t("rgba(255,255,255,0.92)", "rgba(255,255,255,0.32)"),
        "glass_specular_soft": _t("rgba(255,255,255,0.68)", "rgba(255,255,255,0.16)"),
        "glass_rim": _t("rgba(32,26,20,0.11)", "rgba(255,248,240,0.10)"),
        "glass_rim_hover": _t("rgba(200,90,52,0.42)", "rgba(255,255,255,0.28)"),
        "glass_shadow": _t("rgba(24,18,12,0.10)", "rgba(0,0,0,0.42)"),
        "glass_backdrop_tint": _t("rgba(255,253,249,0.52)", "rgba(32,29,34,0.48)"),
        "ambient_a": _t("rgba(246,192,162,0.44)", "rgba(232,128,88,0.19)"),
        "ambient_b": _t("rgba(182,212,248,0.38)", "rgba(92,144,232,0.15)"),
        "ambient_c": _t("rgba(242,222,190,0.36)", "rgba(184,132,172,0.12)"),
    },
    "slate": {
        "name": "冰晶晴空",
        "desc": "冰川冷白 / 午夜石墨 + Apple 系统蓝，零色偏专业看图",
        "accent_rgb": {"light": (0, 113, 227), "dark": (64, 156, 255)},
        "brand_hex": "#0071E3",
        "clay_hex": "#409CFF",
        "clay_hover": _t("#005EC0", "#6CB4FF"),
        "root_bg": _t("#EEF2F7", "#0F1218"),
        "surface0": _t("#F9FBFE", "#161B23"),
        "surface1": _t("#EEF2F7", "#0F1218"),
        "surface2": _t("#FFFFFF", "#1D2430"),
        "surface3": _t("#F3F6FA", "#232B38"),
        "text": _t("#111827", "#F2F5FA"),
        "text_2": _t("#4B5565", "#A2AEBF"),
        "text_3": _t("#6C7686", "#7D899C"),
        "text_on_clay": _t("#FFFFFF", "#FFFFFF"),
        "border": _t("rgba(15,23,42,0.11)", "rgba(226,236,255,0.12)"),
        "border_strong": _t("rgba(15,23,42,0.22)", "rgba(226,236,255,0.24)"),
        "border_soft": _t("rgba(15,23,42,0.06)", "rgba(226,236,255,0.07)"),
        "clay": _t("#0071E3", "#409CFF"),
        "muted": _t("#E6ECF4", "#222936"),
        "hover": _t("rgba(15,23,42,0.055)", "rgba(255,255,255,0.08)"),
        "seg_track": _t("rgba(15,23,42,0.068)", "rgba(255,255,255,0.085)"),
        "seg_pill": _t("rgba(255,255,255,0.92)", "rgba(48,58,74,0.88)"),
        "ok": _t("#059669", "#34D399"),
        "warn": _t("#C87A04", "#FBBF24"),
        "danger": _t("#D92D20", "#F97066"),
        "info": _t("#6D4AE6", "#A78BFA"),
        "glass_bar": _t("rgba(248,251,255,0.72)", "rgba(20,25,34,0.68)"),
        "glass_panel": _t("rgba(248,251,255,0.62)", "rgba(18,22,30,0.58)"),
        "glass_card": _t("rgba(255,255,255,0.78)", "rgba(28,34,46,0.66)"),
        "glass_elevated": _t("rgba(255,255,255,0.84)", "rgba(28,34,46,0.78)"),
        "glass_specular": _t("rgba(255,255,255,0.95)", "rgba(235,244,255,0.34)"),
        "glass_specular_soft": _t("rgba(255,255,255,0.72)", "rgba(235,244,255,0.17)"),
        "glass_rim": _t("rgba(15,23,42,0.11)", "rgba(226,236,255,0.10)"),
        "glass_rim_hover": _t("rgba(0,113,227,0.42)", "rgba(120,186,255,0.34)"),
        "glass_shadow": _t("rgba(15,23,42,0.10)", "rgba(0,0,0,0.44)"),
        "glass_backdrop_tint": _t("rgba(252,254,255,0.54)", "rgba(24,30,42,0.48)"),
        "ambient_a": _t("rgba(148,200,255,0.44)", "rgba(64,156,255,0.21)"),
        "ambient_b": _t("rgba(192,188,255,0.36)", "rgba(130,116,245,0.16)"),
        "ambient_c": _t("rgba(186,236,246,0.34)", "rgba(56,189,248,0.12)"),
    },
    "sage": {
        "name": "清岚玉露",
        "desc": "晨雾玉白 / 深松烟夜幕 + 碧玉青瓷，低疲劳通透护眼",
        "accent_rgb": {"light": (13, 122, 110), "dark": (45, 212, 191)},
        "brand_hex": "#0D7A6E",
        "clay_hex": "#2DD4BF",
        "clay_hover": _t("#0A6258", "#5EEAD4"),
        "root_bg": _t("#EDF2F0", "#0E1412"),
        "surface0": _t("#F8FCFA", "#151D1A"),
        "surface1": _t("#EDF2F0", "#0E1412"),
        "surface2": _t("#FFFFFF", "#1B2521"),
        "surface3": _t("#F2F7F4", "#212D28"),
        "text": _t("#15221C", "#ECF5F1"),
        "text_2": _t("#4E6258", "#9BB1A6"),
        "text_3": _t("#71857B", "#788E83"),
        "text_on_clay": _t("#FFFFFF", "#062522"),
        "border": _t("rgba(20,40,32,0.11)", "rgba(220,248,236,0.12)"),
        "border_strong": _t("rgba(20,40,32,0.22)", "rgba(220,248,236,0.24)"),
        "border_soft": _t("rgba(20,40,32,0.06)", "rgba(220,248,236,0.07)"),
        "clay": _t("#0D7A6E", "#2DD4BF"),
        "muted": _t("#E4ECE7", "#202B26"),
        "hover": _t("rgba(21,34,28,0.055)", "rgba(255,255,255,0.08)"),
        "seg_track": _t("rgba(21,34,28,0.068)", "rgba(255,255,255,0.085)"),
        "seg_pill": _t("rgba(255,255,255,0.92)", "rgba(42,58,51,0.88)"),
        "ok": _t("#059669", "#34D399"),
        "warn": _t("#C27803", "#FBBF24"),
        "danger": _t("#D6302B", "#F87171"),
        "info": _t("#2563EB", "#60A5FA"),
        "glass_bar": _t("rgba(247,252,249,0.72)", "rgba(18,26,23,0.68)"),
        "glass_panel": _t("rgba(247,252,249,0.62)", "rgba(16,23,20,0.58)"),
        "glass_card": _t("rgba(255,255,255,0.78)", "rgba(26,37,32,0.66)"),
        "glass_elevated": _t("rgba(255,255,255,0.84)", "rgba(26,37,32,0.78)"),
        "glass_specular": _t("rgba(255,255,255,0.94)", "rgba(226,255,244,0.32)"),
        "glass_specular_soft": _t("rgba(255,255,255,0.70)", "rgba(226,255,244,0.16)"),
        "glass_rim": _t("rgba(20,40,32,0.11)", "rgba(220,248,236,0.10)"),
        "glass_rim_hover": _t("rgba(13,122,110,0.40)", "rgba(45,212,191,0.34)"),
        "glass_shadow": _t("rgba(12,28,22,0.10)", "rgba(0,0,0,0.44)"),
        "glass_backdrop_tint": _t("rgba(250,254,252,0.54)", "rgba(22,32,28,0.48)"),
        "ambient_a": _t("rgba(148,226,204,0.42)", "rgba(45,212,191,0.18)"),
        "ambient_b": _t("rgba(182,216,246,0.36)", "rgba(56,189,248,0.13)"),
        "ambient_c": _t("rgba(224,234,196,0.34)", "rgba(16,185,129,0.12)"),
    },
    "obsidian": {
        "name": "星际曜黑",
        "desc": "钛金属银白 / visionOS 纯黑 + 星穹冰蓝，锐利通透",
        "accent_rgb": {"light": (24, 24, 27), "dark": (56, 189, 248)},
        "brand_hex": "#18181B",
        "clay_hex": "#38BDF8",
        "clay_hover": _t("#27272A", "#7DD3FC"),
        "root_bg": _t("#F2F3F6", "#08090C"),
        "surface0": _t("#FFFFFF", "#111216"),
        "surface1": _t("#F2F3F6", "#08090C"),
        "surface2": _t("#FFFFFF", "#181A20"),
        "surface3": _t("#F4F5F8", "#20222A"),
        "text": _t("#0A0A0D", "#FAFAFC"),
        "text_2": _t("#4E4E57", "#A4A6B0"),
        "text_3": _t("#71717A", "#7C7E8A"),
        "text_on_clay": _t("#FFFFFF", "#052B44"),
        "border": _t("rgba(9,9,11,0.12)", "rgba(255,255,255,0.12)"),
        "border_strong": _t("rgba(9,9,11,0.24)", "rgba(255,255,255,0.25)"),
        "border_soft": _t("rgba(9,9,11,0.06)", "rgba(255,255,255,0.07)"),
        "clay": _t("#18181B", "#38BDF8"),
        "muted": _t("#E8E9EE", "#21232B"),
        "hover": _t("rgba(9,9,11,0.055)", "rgba(255,255,255,0.08)"),
        "seg_track": _t("rgba(9,9,11,0.068)", "rgba(255,255,255,0.085)"),
        "seg_pill": _t("rgba(255,255,255,0.94)", "rgba(44,47,56,0.88)"),
        "ok": _t("#059669", "#34D399"),
        "warn": _t("#D97706", "#FBBF24"),
        "danger": _t("#E11D48", "#FB7185"),
        "info": _t("#4F46E5", "#818CF8"),
        "glass_bar": _t("rgba(252,252,254,0.74)", "rgba(15,16,21,0.72)"),
        "glass_panel": _t("rgba(250,251,253,0.64)", "rgba(13,14,19,0.62)"),
        "glass_card": _t("rgba(255,255,255,0.78)", "rgba(24,26,32,0.68)"),
        "glass_elevated": _t("rgba(255,255,255,0.86)", "rgba(24,26,32,0.80)"),
        "glass_specular": _t("rgba(255,255,255,0.96)", "rgba(255,255,255,0.34)"),
        "glass_specular_soft": _t("rgba(255,255,255,0.74)", "rgba(255,255,255,0.16)"),
        "glass_rim": _t("rgba(9,9,11,0.12)", "rgba(255,255,255,0.11)"),
        "glass_rim_hover": _t("rgba(24,24,27,0.38)", "rgba(56,189,248,0.40)"),
        "glass_shadow": _t("rgba(0,0,0,0.11)", "rgba(0,0,0,0.52)"),
        "glass_backdrop_tint": _t("rgba(254,254,255,0.56)", "rgba(18,20,26,0.50)"),
        "ambient_a": _t("rgba(196,204,224,0.42)", "rgba(56,189,248,0.19)"),
        "ambient_b": _t("rgba(216,212,238,0.36)", "rgba(129,140,248,0.16)"),
        "ambient_c": _t("rgba(202,226,242,0.32)", "rgba(148,163,184,0.11)"),
    },
}

# ============================================================ 三档卡片密度
DENSITY_ORDER = ("compact", "standard", "large")
DENSITIES = {
    "compact": {
        "label": "紧凑", "short": "密",
        "card_w": 164, "card_h": 192, "grid_w": 172, "grid_h": 200,
        "footer_h": 48, "show_reason": False,
    },
    "standard": {
        "label": "标准", "short": "中",
        "card_w": 196, "card_h": 234, "grid_w": 204, "grid_h": 242,
        "footer_h": 68, "show_reason": True,
    },
    "large": {
        "label": "大图", "short": "大",
        "card_w": 252, "card_h": 286, "grid_w": 260, "grid_h": 294,
        "footer_h": 68, "show_reason": True,
    },
}

DEFAULT_PALETTE = "atelier"
DEFAULT_DENSITY = "compact"

# ============================================================ 动态令牌视图（向后兼容旧属性名）
CLAY = "#E88058"
BRAND = "#C85A34"
CLAY_HOVER = _t("#AE4926", "#F19A78")
ACCENT_RGB = {"light": (200, 90, 52), "dark": (232, 128, 88)}
_ACTIVE_PALETTE = DEFAULT_PALETTE


def _hex_rgb(hex_color: str) -> tuple[int, int, int]:
    s = hex_color.lstrip("#")
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


class T:
    """当前激活主题色盘的浅/深令牌集合。用法：c(dark, T.surface1)。"""

    root_bg = _t("#F2EFEA", "#131214")
    surface0 = _t("#FCFAF7", "#1B1A1D")
    surface1 = _t("#F2EFEA", "#131214")
    surface2 = _t("#FFFFFF", "#232125")
    surface3 = _t("#F7F4EF", "#2A282D")

    text = _t("#1D1B18", "#F5F2EE")
    text_2 = _t("#5E5850", "#B0A9A0")
    text_3 = _t("#827B72", "#8B847B")
    text_on_clay = _t("#FFFFFF", "#FFFFFF")

    border = _t("rgba(34,28,22,0.12)", "rgba(255,250,245,0.12)")
    border_strong = _t("rgba(34,28,22,0.22)", "rgba(255,250,245,0.24)")
    border_soft = _t("rgba(34,28,22,0.07)", "rgba(255,250,245,0.07)")
    border_clay = _t("rgba(200,90,52,0.36)", "rgba(232,128,88,0.44)")

    clay = _t("#C85A34", "#E88058")
    muted = _t("#EAE5DD", "#282529")
    hover = _t("rgba(29,27,24,0.055)", "rgba(255,255,255,0.08)")
    clay_fill = _t("rgba(200,90,52,0.10)", "rgba(232,128,88,0.16)")
    seg_track = _t("rgba(29,27,24,0.068)", "rgba(255,255,255,0.085)")
    seg_pill = _t("rgba(255,255,255,0.92)", "rgba(58,54,58,0.86)")

    ok = _t("#248A5A", "#4ADE9B")
    warn = _t("#B27214", "#F2BD57")
    danger = _t("#C9342C", "#F46E66")
    info = _t("#2563B8", "#79AEFA")

    # 光学玻璃与环境光令牌
    glass_bar = _t("rgba(253,251,247,0.72)", "rgba(26,24,28,0.68)")
    glass_panel = _t("rgba(253,251,248,0.62)", "rgba(24,22,26,0.58)")
    glass_card = _t("rgba(255,255,255,0.76)", "rgba(38,35,39,0.66)")
    glass_elevated = _t("rgba(255,254,252,0.82)", "rgba(36,33,38,0.76)")
    glass_specular = _t("rgba(255,255,255,0.92)", "rgba(255,255,255,0.32)")
    glass_specular_soft = _t("rgba(255,255,255,0.68)", "rgba(255,255,255,0.16)")
    glass_rim = _t("rgba(32,26,20,0.11)", "rgba(255,248,240,0.10)")
    glass_rim_hover = _t("rgba(200,90,52,0.42)", "rgba(255,255,255,0.28)")
    glass_shadow = _t("rgba(24,18,12,0.10)", "rgba(0,0,0,0.42)")
    glass_backdrop_tint = _t("rgba(255,253,249,0.52)", "rgba(32,29,34,0.48)")
    ambient_a = _t("rgba(246,192,162,0.44)", "rgba(232,128,88,0.19)")
    ambient_b = _t("rgba(182,212,248,0.38)", "rgba(92,144,232,0.15)")
    ambient_c = _t("rgba(242,222,190,0.36)", "rgba(184,132,172,0.12)")

    fill = {}
    edge = {}


ROLE_BY_VERDICT = {"ad": "danger", "suspect": "warn", "error": "info", "clean": "ok"}
_ROLE_FG = {}


def set_palette(name: str) -> str:
    """切换当前激活的主题色盘，原地同步更新全部颜色与光学玻璃令牌。"""
    global CLAY, BRAND, CLAY_HOVER, ACCENT_RGB, _ACTIVE_PALETTE
    key = name if name in PALETTES else DEFAULT_PALETTE
    spec = PALETTES[key]
    _ACTIVE_PALETTE = key
    CLAY = spec["clay_hex"]
    BRAND = spec["brand_hex"]
    CLAY_HOVER = dict(spec["clay_hover"])
    ACCENT_RGB = dict(spec["accent_rgb"])

    for field in (
        "root_bg", "surface0", "surface1", "surface2", "surface3",
        "text", "text_2", "text_3", "text_on_clay",
        "border", "border_strong", "border_soft",
        "clay", "muted", "hover", "seg_track", "seg_pill",
        "ok", "warn", "danger", "info",
        "glass_bar", "glass_panel", "glass_card", "glass_elevated",
        "glass_specular", "glass_specular_soft", "glass_rim",
        "glass_rim_hover", "glass_shadow", "glass_backdrop_tint",
        "ambient_a", "ambient_b", "ambient_c",
    ):
        setattr(T, field, dict(spec[field]))

    ar_l, ar_d = spec["accent_rgb"]["light"], spec["accent_rgb"]["dark"]
    T.clay_fill = _t(_rgba(ar_l, 0.10), _rgba(ar_d, 0.16))
    T.border_clay = _t(_rgba(ar_l, 0.36), _rgba(ar_d, 0.44))

    ok_l, ok_d = _hex_rgb(spec["ok"]["light"]), _hex_rgb(spec["ok"]["dark"])
    wn_l, wn_d = _hex_rgb(spec["warn"]["light"]), _hex_rgb(spec["warn"]["dark"])
    dg_l, dg_d = _hex_rgb(spec["danger"]["light"]), _hex_rgb(spec["danger"]["dark"])
    in_l, in_d = _hex_rgb(spec["info"]["light"]), _hex_rgb(spec["info"]["dark"])
    gy_l, gy_d = _hex_rgb(spec["text_2"]["light"]), _hex_rgb(spec["text_2"]["dark"])

    T.fill = {
        "ok": _t(_rgba(ok_l, 0.12), _rgba(ok_d, 0.16)),
        "warn": _t(_rgba(wn_l, 0.13), _rgba(wn_d, 0.16)),
        "danger": _t(_rgba(dg_l, 0.11), _rgba(dg_d, 0.16)),
        "info": _t(_rgba(in_l, 0.12), _rgba(in_d, 0.16)),
        "clay": _t(_rgba(ar_l, 0.11), _rgba(ar_d, 0.16)),
        "gray": _t(_rgba(gy_l, 0.10), _rgba(gy_d, 0.14)),
    }
    T.edge = {
        "ok": _t(_rgba(ok_l, 0.34), _rgba(ok_d, 0.40)),
        "warn": _t(_rgba(wn_l, 0.36), _rgba(wn_d, 0.42)),
        "danger": _t(_rgba(dg_l, 0.34), _rgba(dg_d, 0.40)),
        "info": _t(_rgba(in_l, 0.34), _rgba(in_d, 0.40)),
        "clay": _t(_rgba(ar_l, 0.42), _rgba(ar_d, 0.46)),
        "gray": _t(_rgba(gy_l, 0.22), _rgba(gy_d, 0.28)),
    }
    _ROLE_FG.clear()
    _ROLE_FG.update({
        "ok": T.ok, "warn": T.warn, "danger": T.danger,
        "info": T.info, "clay": T.clay, "gray": T.text_2,
    })
    return key


def get_palette() -> str:
    return _ACTIVE_PALETTE


def palette_label(name: str) -> str:
    return PALETTES.get(name, PALETTES[DEFAULT_PALETTE])["name"]


def accent_rgb(dark: bool) -> tuple[int, int, int]:
    return ACCENT_RGB["dark" if dark else "light"]


def density_spec(name: str) -> dict:
    return DENSITIES.get(name, DENSITIES[DEFAULT_DENSITY])


def c(dark: bool, token: dict) -> str:
    """取当前主题下的色值。"""
    return token["dark" if dark else "light"]


def sem(dark: bool, role):
    """语义角色三件套：(主色, 填充, 边框)。"""
    key = ROLE_BY_VERDICT.get(role, role)
    if key not in _ROLE_FG:
        key = "gray"
    return c(dark, _ROLE_FG[key]), c(dark, T.fill[key]), c(dark, T.edge[key])


def pill_qss(dark: bool, role: str, radius: int = 12, pad: str = "2px 10px",
             border: bool = False) -> str:
    """语义色药丸 QSS（使用具体像素圆角，避免 Qt 将 999px 渲染为直角）。"""
    fg, fill, edge = sem(dark, role)
    b = f" border: 1px solid {edge};" if border else ""
    return f"background: {fill};{b} border-radius: {radius}px; padding: {pad}; color: {fg};"


def glass_pill_qss(dark: bool, role: str = "gray", radius: int = 12, pad: str = "2px 10px") -> str:
    """Apple 光学玻璃语义药丸 QSS（保留语义填充色并叠加顶部镜面折射细边）。"""
    fg, fill, edge = sem(dark, role)
    spec_top = c(dark, T.glass_specular_soft)
    return (
        f"background: {fill};"
        f" border-top: 1px solid {spec_top};"
        f" border-left: 1px solid {edge};"
        f" border-right: 1px solid {edge};"
        f" border-bottom: 1px solid {edge};"
        f" border-radius: {radius}px; padding: {pad}; color: {fg};"
    )


# 初始化默认主题色盘
set_palette(DEFAULT_PALETTE)

# ============================================================ 圆角 / 尺寸 / 动效
R_SM = 4
R_MD = 7
R_LG = 9
R_PANEL = 12
R_CARD = 14
R_XL = 18
R_PILL = 12

H_MD = 32
DUR_BASE = 220
EASE_OUT = QEasingCurve.OutCubic
TOAST_MS = 3000
TOAST_MARGIN = 16
CARD_HOVER_LIFT = -2.5
