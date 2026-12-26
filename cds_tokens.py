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
        "accent_rgb": {"light": (168, 64, 28), "dark": (236, 132, 94)},
        "brand_hex": "#A8401C",
        "clay_hex": "#EC845E",
        "clay_hover": _t("#8F3415", "#F39D7D"),
        "root_bg": _t("#F6F4F0", "#131316"),
        "surface0": _t("#FFFFFF", "#1B1B1F"),
        "surface1": _t("#F6F4F0", "#131316"),
        "surface2": _t("#FFFFFF", "#232328"),
        "surface3": _t("#F1EFEA", "#2B2B31"),
        "text": _t("#1D1B18", "#F4F2EE"),
        "text_2": _t("#544F48", "#B8B1A8"),
        "text_3": _t("#666058", "#A59E96"),
        "text_on_clay": _t("#FFFFFF", "#1A120E"),
        "border": _t("rgba(28,24,20,0.11)", "rgba(255,250,245,0.11)"),
        "border_strong": _t("rgba(28,24,20,0.20)", "rgba(255,250,245,0.22)"),
        "border_soft": _t("rgba(28,24,20,0.06)", "rgba(255,250,245,0.07)"),
        "clay": _t("#A8401C", "#EC845E"),
        "muted": _t("#ECE8E1", "#28272C"),
        "hover": _t("rgba(29,27,24,0.055)", "rgba(255,255,255,0.075)"),
        "seg_track": _t("rgba(29,27,24,0.06)", "rgba(255,255,255,0.075)"),
        "seg_pill": _t("#FFFFFF", "rgba(56,54,60,0.96)"),
        "scrollbar": _t("rgba(28,24,20,0.20)", "rgba(255,250,245,0.20)"),
        "scrollbar_hover": _t("rgba(28,24,20,0.38)", "rgba(255,250,245,0.38)"),
        "ok": _t("#116B41", "#4ADE9B"),
        "warn": _t("#8A5006", "#F2BD57"),
        "danger": _t("#B5261E", "#F97B74"),
        "danger_solid": _t("#B82820", "#C9342C"),
        "danger_solid_hover": _t("#9E1F18", "#D63B32"),
        "info": _t("#1F57A8", "#79AEFA"),
        # 光学玻璃与通透环境光令牌
        "glass_bar": _t("rgba(255,254,251,0.86)", "rgba(26,26,30,0.84)"),
        "glass_panel": _t("rgba(253,251,248,0.82)", "rgba(24,24,28,0.80)"),
        "glass_card": _t("rgba(255,253,250,0.90)", "rgba(34,34,39,0.84)"),
        "glass_elevated": _t("rgba(255,254,252,0.94)", "rgba(36,35,41,0.92)"),
        "glass_specular": _t("rgba(255,255,255,0.78)", "rgba(255,255,255,0.20)"),
        "glass_specular_soft": _t("rgba(255,255,255,0.48)", "rgba(255,255,255,0.12)"),
        "glass_rim": _t("rgba(28,24,20,0.10)", "rgba(255,250,245,0.11)"),
        "glass_rim_hover": _t("rgba(168,64,28,0.40)", "rgba(255,255,255,0.26)"),
        "glass_shadow": _t("rgba(24,18,12,0.08)", "rgba(0,0,0,0.36)"),
        "glass_backdrop_tint": _t("rgba(255,254,251,0.84)", "rgba(28,27,32,0.82)"),
        "ambient_a": _t("rgba(244,194,166,0.26)", "rgba(232,124,84,0.17)"),
        "ambient_b": _t("rgba(188,214,248,0.22)", "rgba(92,144,232,0.13)"),
        "ambient_c": _t("rgba(240,224,196,0.22)", "rgba(176,136,174,0.12)"),
    },
    "slate": {
        "name": "冰晶晴空",
        "desc": "冰川冷白 / 午夜石墨 + Apple 系统蓝，零色偏专业看图",
        "accent_rgb": {"light": (0, 96, 194), "dark": (104, 172, 252)},
        "brand_hex": "#0060C2",
        "clay_hex": "#68ACFC",
        "clay_hover": _t("#004DA0", "#93C5FD"),
        "root_bg": _t("#F3F6FA", "#0F1218"),
        "surface0": _t("#FFFFFF", "#161B23"),
        "surface1": _t("#F3F6FA", "#0F1218"),
        "surface2": _t("#FFFFFF", "#1D2430"),
        "surface3": _t("#EDF1F6", "#232B38"),
        "text": _t("#111827", "#F2F5FA"),
        "text_2": _t("#465060", "#AAB6C7"),
        "text_3": _t("#566070", "#9AA6BA"),
        "text_on_clay": _t("#FFFFFF", "#08182E"),
        "border": _t("rgba(15,23,42,0.11)", "rgba(226,236,255,0.11)"),
        "border_strong": _t("rgba(15,23,42,0.20)", "rgba(226,236,255,0.22)"),
        "border_soft": _t("rgba(15,23,42,0.06)", "rgba(226,236,255,0.07)"),
        "clay": _t("#0060C2", "#68ACFC"),
        "muted": _t("#E8EEF5", "#222936"),
        "hover": _t("rgba(15,23,42,0.055)", "rgba(255,255,255,0.075)"),
        "seg_track": _t("rgba(15,23,42,0.06)", "rgba(255,255,255,0.075)"),
        "seg_pill": _t("#FFFFFF", "rgba(48,58,74,0.96)"),
        "scrollbar": _t("rgba(15,23,42,0.19)", "rgba(226,236,255,0.20)"),
        "scrollbar_hover": _t("rgba(15,23,42,0.36)", "rgba(226,236,255,0.38)"),
        "ok": _t("#046C4E", "#34D399"),
        "warn": _t("#8A5003", "#FBBF24"),
        "danger": _t("#B52118", "#FA7A70"),
        "danger_solid": _t("#B8241A", "#C9342C"),
        "danger_solid_hover": _t("#9E1C14", "#D63B32"),
        "info": _t("#5E3DD6", "#A78BFA"),
        "glass_bar": _t("rgba(251,253,255,0.86)", "rgba(20,25,34,0.84)"),
        "glass_panel": _t("rgba(248,251,255,0.82)", "rgba(18,22,30,0.80)"),
        "glass_card": _t("rgba(252,254,255,0.90)", "rgba(28,34,46,0.84)"),
        "glass_elevated": _t("rgba(254,255,255,0.94)", "rgba(28,34,46,0.92)"),
        "glass_specular": _t("rgba(255,255,255,0.80)", "rgba(235,244,255,0.20)"),
        "glass_specular_soft": _t("rgba(255,255,255,0.50)", "rgba(235,244,255,0.12)"),
        "glass_rim": _t("rgba(15,23,42,0.10)", "rgba(226,236,255,0.11)"),
        "glass_rim_hover": _t("rgba(0,96,194,0.40)", "rgba(120,186,255,0.32)"),
        "glass_shadow": _t("rgba(15,23,42,0.08)", "rgba(0,0,0,0.38)"),
        "glass_backdrop_tint": _t("rgba(252,254,255,0.84)", "rgba(22,28,40,0.82)"),
        "ambient_a": _t("rgba(152,202,255,0.26)", "rgba(59,130,246,0.17)"),
        "ambient_b": _t("rgba(196,192,255,0.22)", "rgba(130,116,245,0.13)"),
        "ambient_c": _t("rgba(186,234,246,0.22)", "rgba(56,189,248,0.12)"),
    },
    "sage": {
        "name": "清岚玉露",
        "desc": "晨雾玉白 / 深松烟夜幕 + 碧玉青瓷，低疲劳通透护眼",
        "accent_rgb": {"light": (10, 108, 97), "dark": (45, 212, 191)},
        "brand_hex": "#0A6C61",
        "clay_hex": "#2DD4BF",
        "clay_hover": _t("#08584F", "#5EEAD4"),
        "root_bg": _t("#F3F7F5", "#111615"),
        "surface0": _t("#FFFFFF", "#171E1C"),
        "surface1": _t("#F3F7F5", "#111615"),
        "surface2": _t("#FFFFFF", "#1D2624"),
        "surface3": _t("#ECF2EF", "#232E2B"),
        "text": _t("#15221C", "#ECF5F1"),
        "text_2": _t("#465950", "#A5BBB0"),
        "text_3": _t("#54675D", "#99B0A5"),
        "text_on_clay": _t("#FFFFFF", "#042420"),
        "border": _t("rgba(20,40,32,0.11)", "rgba(220,248,236,0.11)"),
        "border_strong": _t("rgba(20,40,32,0.20)", "rgba(220,248,236,0.22)"),
        "border_soft": _t("rgba(20,40,32,0.06)", "rgba(220,248,236,0.07)"),
        "clay": _t("#0A6C61", "#2DD4BF"),
        "muted": _t("#E5EDE9", "#212B28"),
        "hover": _t("rgba(21,34,28,0.055)", "rgba(255,255,255,0.075)"),
        "seg_track": _t("rgba(21,34,28,0.06)", "rgba(255,255,255,0.075)"),
        "seg_pill": _t("#FFFFFF", "rgba(44,58,53,0.96)"),
        "scrollbar": _t("rgba(20,40,32,0.19)", "rgba(220,248,236,0.20)"),
        "scrollbar_hover": _t("rgba(20,40,32,0.36)", "rgba(220,248,236,0.38)"),
        "ok": _t("#046C4E", "#34D399"),
        "warn": _t("#8A5003", "#FBBF24"),
        "danger": _t("#B5211D", "#F87171"),
        "danger_solid": _t("#B82420", "#C9342C"),
        "danger_solid_hover": _t("#9E1C18", "#D63B32"),
        "info": _t("#1D54C8", "#60A5FA"),
        "glass_bar": _t("rgba(251,254,252,0.86)", "rgba(21,28,26,0.84)"),
        "glass_panel": _t("rgba(248,252,250,0.82)", "rgba(19,25,23,0.80)"),
        "glass_card": _t("rgba(251,255,253,0.90)", "rgba(28,36,33,0.84)"),
        "glass_elevated": _t("rgba(253,255,254,0.94)", "rgba(28,37,34,0.92)"),
        "glass_specular": _t("rgba(255,255,255,0.80)", "rgba(226,255,244,0.20)"),
        "glass_specular_soft": _t("rgba(255,255,255,0.50)", "rgba(226,255,244,0.12)"),
        "glass_rim": _t("rgba(20,40,32,0.10)", "rgba(220,248,236,0.11)"),
        "glass_rim_hover": _t("rgba(10,108,97,0.40)", "rgba(45,212,191,0.32)"),
        "glass_shadow": _t("rgba(12,28,22,0.08)", "rgba(0,0,0,0.38)"),
        "glass_backdrop_tint": _t("rgba(250,254,252,0.84)", "rgba(20,28,25,0.82)"),
        "ambient_a": _t("rgba(150,228,204,0.25)", "rgba(45,212,191,0.15)"),
        "ambient_b": _t("rgba(182,218,248,0.21)", "rgba(56,189,248,0.12)"),
        "ambient_c": _t("rgba(220,236,196,0.21)", "rgba(16,185,129,0.12)"),
    },
    "obsidian": {
        "name": "星际曜黑",
        "desc": "钛金属银白 / visionOS 纯黑 + 星穹冰蓝，锐利通透",
        "accent_rgb": {"light": (24, 24, 27), "dark": (56, 189, 248)},
        "brand_hex": "#18181B",
        "clay_hex": "#38BDF8",
        "clay_hover": _t("#323238", "#7DD3FC"),
        "root_bg": _t("#F5F6F8", "#0E1014"),
        "surface0": _t("#FFFFFF", "#15171D"),
        "surface1": _t("#F5F6F8", "#0E1014"),
        "surface2": _t("#FFFFFF", "#1B1E26"),
        "surface3": _t("#EEF0F4", "#22252E"),
        "text": _t("#0A0A0D", "#FAFAFC"),
        "text_2": _t("#494952", "#ACAEB8"),
        "text_3": _t("#585862", "#9B9EAA"),
        "text_on_clay": _t("#FFFFFF", "#052336"),
        "border": _t("rgba(9,9,11,0.11)", "rgba(255,255,255,0.11)"),
        "border_strong": _t("rgba(9,9,11,0.22)", "rgba(255,255,255,0.22)"),
        "border_soft": _t("rgba(9,9,11,0.06)", "rgba(255,255,255,0.07)"),
        "clay": _t("#18181B", "#38BDF8"),
        "muted": _t("#E8E9EE", "#22252E"),
        "hover": _t("rgba(9,9,11,0.055)", "rgba(255,255,255,0.075)"),
        "seg_track": _t("rgba(9,9,11,0.06)", "rgba(255,255,255,0.075)"),
        "seg_pill": _t("#FFFFFF", "rgba(46,50,60,0.96)"),
        "scrollbar": _t("rgba(9,9,11,0.19)", "rgba(255,255,255,0.20)"),
        "scrollbar_hover": _t("rgba(9,9,11,0.36)", "rgba(255,255,255,0.38)"),
        "ok": _t("#046C4E", "#34D399"),
        "warn": _t("#8A4E03", "#FBBF24"),
        "danger": _t("#B81439", "#FB7185"),
        "danger_solid": _t("#B81439", "#CC293E"),
        "danger_solid_hover": _t("#9D1030", "#DB354B"),
        "info": _t("#4338CA", "#818CF8"),
        "glass_bar": _t("rgba(254,254,255,0.86)", "rgba(19,21,27,0.84)"),
        "glass_panel": _t("rgba(251,252,254,0.82)", "rgba(17,19,24,0.80)"),
        "glass_card": _t("rgba(254,254,255,0.90)", "rgba(26,29,36,0.84)"),
        "glass_elevated": _t("rgba(255,255,255,0.94)", "rgba(26,29,36,0.92)"),
        "glass_specular": _t("rgba(255,255,255,0.80)", "rgba(255,255,255,0.20)"),
        "glass_specular_soft": _t("rgba(255,255,255,0.50)", "rgba(255,255,255,0.12)"),
        "glass_rim": _t("rgba(9,9,11,0.10)", "rgba(255,255,255,0.11)"),
        "glass_rim_hover": _t("rgba(24,24,27,0.36)", "rgba(56,189,248,0.38)"),
        "glass_shadow": _t("rgba(0,0,0,0.08)", "rgba(0,0,0,0.44)"),
        "glass_backdrop_tint": _t("rgba(254,254,255,0.84)", "rgba(18,20,26,0.82)"),
        "ambient_a": _t("rgba(192,202,226,0.24)", "rgba(56,189,248,0.16)"),
        "ambient_b": _t("rgba(212,208,238,0.21)", "rgba(129,140,248,0.13)"),
        "ambient_c": _t("rgba(198,226,244,0.21)", "rgba(148,163,184,0.12)"),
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
CLAY = "#E0744C"
BRAND = "#B84A24"
CLAY_HOVER = _t("#9E3D1C", "#EB8E6B")
ACCENT_RGB = {"light": (184, 74, 36), "dark": (224, 116, 76)}
_ACTIVE_PALETTE = DEFAULT_PALETTE


def _hex_rgb(hex_color: str) -> tuple[int, int, int]:
    s = hex_color.lstrip("#")
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


class T:
    """当前激活主题色盘的浅/深令牌集合。用法：c(dark, T.surface1)。"""

    root_bg = _t("#F6F4F0", "#131316")
    surface0 = _t("#FFFFFF", "#1B1B1F")
    surface1 = _t("#F6F4F0", "#131316")
    surface2 = _t("#FFFFFF", "#232328")
    surface3 = _t("#F1EFEA", "#2B2B31")

    text = _t("#1D1B18", "#F4F2EE")
    text_2 = _t("#5A554E", "#B2ABA2")
    text_3 = _t("#837C73", "#8D867E")
    text_on_clay = _t("#FFFFFF", "#FFFFFF")

    border = _t("rgba(28,24,20,0.11)", "rgba(255,250,245,0.11)")
    border_strong = _t("rgba(28,24,20,0.20)", "rgba(255,250,245,0.22)")
    border_soft = _t("rgba(28,24,20,0.06)", "rgba(255,250,245,0.07)")
    border_clay = _t("rgba(200,90,52,0.36)", "rgba(224,116,76,0.44)")

    clay = _t("#C85A34", "#E0744C")
    muted = _t("#ECE8E1", "#28272C")
    hover = _t("rgba(29,27,24,0.055)", "rgba(255,255,255,0.075)")
    clay_fill = _t("rgba(200,90,52,0.10)", "rgba(224,116,76,0.16)")
    seg_track = _t("rgba(29,27,24,0.06)", "rgba(255,255,255,0.075)")
    seg_pill = _t("#FFFFFF", "rgba(56,54,60,0.96)")
    scrollbar = _t("rgba(28,24,20,0.20)", "rgba(255,250,245,0.20)")
    scrollbar_hover = _t("rgba(28,24,20,0.38)", "rgba(255,250,245,0.38)")

    ok = _t("#157347", "#4ADE9B")
    warn = _t("#965908", "#F2BD57")
    danger = _t("#C9342C", "#F46E66")
    danger_solid = _t("#C9342C", "#C9342C")
    danger_solid_hover = _t("#B22922", "#D63B32")
    info = _t("#2563B8", "#79AEFA")

    # 光学玻璃与环境光令牌
    glass_bar = _t("rgba(255,254,252,0.92)", "rgba(26,26,30,0.88)")
    glass_panel = _t("rgba(253,252,250,0.88)", "rgba(24,24,28,0.84)")
    glass_card = _t("rgba(255,255,255,0.94)", "rgba(34,34,39,0.86)")
    glass_elevated = _t("rgba(255,255,255,0.96)", "rgba(36,35,41,0.94)")
    glass_specular = _t("rgba(255,255,255,0.72)", "rgba(255,255,255,0.18)")
    glass_specular_soft = _t("rgba(255,255,255,0.45)", "rgba(255,255,255,0.11)")
    glass_rim = _t("rgba(28,24,20,0.10)", "rgba(255,250,245,0.10)")
    glass_rim_hover = _t("rgba(200,90,52,0.38)", "rgba(255,255,255,0.24)")
    glass_shadow = _t("rgba(24,18,12,0.08)", "rgba(0,0,0,0.36)")
    glass_backdrop_tint = _t("rgba(255,254,252,0.76)", "rgba(30,29,34,0.72)")
    ambient_a = _t("rgba(242,196,170,0.18)", "rgba(224,116,76,0.12)")
    ambient_b = _t("rgba(190,214,246,0.15)", "rgba(92,144,232,0.09)")
    ambient_c = _t("rgba(238,224,200,0.14)", "rgba(170,132,168,0.08)")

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
    CLAY_HOVER.clear()
    CLAY_HOVER.update(spec["clay_hover"])
    ACCENT_RGB.clear()
    ACCENT_RGB.update(spec["accent_rgb"])

    for field in (
        "root_bg", "surface0", "surface1", "surface2", "surface3",
        "text", "text_2", "text_3", "text_on_clay",
        "border", "border_strong", "border_soft",
        "clay", "muted", "hover", "seg_track", "seg_pill",
        "scrollbar", "scrollbar_hover",
        "ok", "warn", "danger", "danger_solid", "danger_solid_hover", "info",
        "glass_bar", "glass_panel", "glass_card", "glass_elevated",
        "glass_specular", "glass_specular_soft", "glass_rim",
        "glass_rim_hover", "glass_shadow", "glass_backdrop_tint",
        "ambient_a", "ambient_b", "ambient_c",
    ):
        existing = getattr(T, field, None)
        if isinstance(existing, dict):
            existing.clear()
            existing.update(spec[field])
        else:
            setattr(T, field, dict(spec[field]))

    ar_l, ar_d = spec["accent_rgb"]["light"], spec["accent_rgb"]["dark"]
    T.clay_fill.clear()
    T.clay_fill.update(_t(_rgba(ar_l, 0.10), _rgba(ar_d, 0.16)))
    T.border_clay.clear()
    T.border_clay.update(_t(_rgba(ar_l, 0.36), _rgba(ar_d, 0.44)))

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


def glass_pill_qss(dark: bool, role: str = "gray", radius: int = 10, pad: str = "2px 10px") -> str:
    """统一语义药丸 QSS（四边单色 1px 描边，避免 Qt 异色 border-top 在圆角接缝处产生白点与毛边）。"""
    fg, fill, edge = sem(dark, role)
    return (
        f"background: {fill};"
        f" border: 1px solid {edge};"
        f" border-radius: {radius}px; padding: {pad}; color: {fg};"
    )


# 初始化默认主题色盘
set_palette(DEFAULT_PALETTE)

# ============================================================ 圆角 / 尺寸 / 动效（统一 3 档几何体系）
R_SM = 6
R_MD = 8
R_LG = 8
R_PANEL = 12
R_CARD = 12
R_XL = 14
R_PILL = 10

H_MD = 32
DUR_BASE = 220
EASE_OUT = QEasingCurve.OutCubic
TOAST_MS = 3000
TOAST_MARGIN = 16
CARD_HOVER_LIFT = -2.5
