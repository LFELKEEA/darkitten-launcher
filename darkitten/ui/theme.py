from __future__ import annotations

LIGHT = {
    "bg": "#F7EFF2",
    "card": "#FFFFFF",
    "card2": "#FDF6F8",
    "border": "#EEDDE3",
    "border_strong": "#E2C9D2",
    "text": "#2A1A21",
    "text2": "#6E5560",
    "muted": "#9C818C",
    "accent": "#D62B50",
    "accent_hover": "#BE1F43",
    "accent_soft": "#FBE8EE",
    "accent_border": "#F3C5D1",
    "hover": "#F9EEF2",
    "input": "#FDF6F8",
    "green": "#178A50",
    "green_soft": "#E4F6EC",
    "orange": "#B06A12",
    "orange_soft": "#FFF0DC",
    "purple": "#7B4FD1",
    "purple_soft": "#F1EAFF",
    "red": "#C92F45",
    "red_soft": "#FCE8EB",
    "hero_a": "#2A0D18",
    "hero_b": "#4B1226",
    "hero_c": "#1D0E24",
    "log_bg": "#170F14",
    "log_text": "#DCC7CF",
    "log_border": "#2E2028",
    "shadow": "rgba(70, 20, 40, 40)",
    "toast": "#2B1A23",
    "toast_text": "#FFFFFF",
}

DARK = {
    "bg": "#120E15",
    "card": "#1B141B",
    "card2": "#241A23",
    "border": "#352631",
    "border_strong": "#4A3342",
    "text": "#F5E9EE",
    "text2": "#CDB4BF",
    "muted": "#A48A96",
    "accent": "#E23A5E",
    "accent_hover": "#F04D70",
    "accent_soft": "#3A1826",
    "accent_border": "#5E2438",
    "hover": "#2A1D29",
    "input": "#221820",
    "green": "#7FE0A8",
    "green_soft": "#17301F",
    "orange": "#F2B35C",
    "orange_soft": "#33240F",
    "purple": "#C79BFF",
    "purple_soft": "#2C1E3E",
    "red": "#FF6B81",
    "red_soft": "#3A1620",
    "hero_a": "#210F1C",
    "hero_b": "#3D1226",
    "hero_c": "#1A0E22",
    "log_bg": "#0D0A0F",
    "log_text": "#D9C4CD",
    "log_border": "#2E2028",
    "shadow": "rgba(0, 0, 0, 90)",
    "toast": "#2B1A23",
    "toast_text": "#FFFFFF",
}

_current = "light"
_current_colors = LIGHT
_current_palette = "sakura"
_current_accent = ""
_current_custom: dict[str, str] = {}
_current_surface = 100
_STYLE_CACHE: dict[tuple, str] = {}


# 个性化配色：一套配色自带底色、卡片、文字和强调色，切换后整个界面
# 都跟着换，不只是强调色变化。每套只写 4 个锚点，其余中性色由
# _light_tone / _dark_tone 按明暗关系派生，避免手写 20 多个色值跑偏。
# 樱花沿用 LIGHT / DARK 原始色（空覆盖），保证默认外观不变。
PALETTES: dict[str, dict[str, dict[str, str] | str]] = {
    "sakura": {"name": "樱花", "light": {}, "dark": {}},
    "midnight": {
        "name": "暗夜",
        "light": {"bg": "#EDF0FB", "card": "#FFFFFF", "text": "#171B2E", "accent": "#3B5BD9"},
        "dark": {"bg": "#0C1020", "card": "#161B2D", "text": "#E5E9F8", "accent": "#6E8CF7"},
    },
    "ocean": {
        "name": "深海",
        "light": {"bg": "#E9F6F7", "card": "#FFFFFF", "text": "#0E2A2E", "accent": "#0E7C86"},
        "dark": {"bg": "#071B20", "card": "#0E2830", "text": "#DCEEF1", "accent": "#38C8D4"},
    },
    "forest": {
        "name": "森林",
        "light": {"bg": "#EDF6EE", "card": "#FFFFFF", "text": "#14261A", "accent": "#2E7D46"},
        "dark": {"bg": "#0A1A10", "card": "#122A1B", "text": "#E1F0E5", "accent": "#63C97F"},
    },
    "amber": {
        "name": "琥珀",
        "light": {"bg": "#FCF3E5", "card": "#FFFFFF", "text": "#2C1E09", "accent": "#B7711A"},
        "dark": {"bg": "#1A1308", "card": "#29200F", "text": "#F4E8D6", "accent": "#F0A83C"},
    },
    "mono": {
        "name": "素白",
        "light": {"bg": "#F4F4F5", "card": "#FFFFFF", "text": "#1C1C1E", "accent": "#3A3A3A"},
        "dark": {"bg": "#101011", "card": "#1B1B1D", "text": "#E9E9EB", "accent": "#D5D5D5"},
    },
    "lavender": {
        "name": "紫罗兰",
        "light": {"bg": "#F3EFFB", "card": "#FFFFFF", "text": "#241B36", "accent": "#7C4DE0"},
        "dark": {"bg": "#120E1C", "card": "#1C1729", "text": "#EDE7F8", "accent": "#A87DF5"},
    },
    "peach": {
        "name": "蜜桃",
        "light": {"bg": "#FDF1EA", "card": "#FFFFFF", "text": "#33200F", "accent": "#D2653A"},
        "dark": {"bg": "#1B110B", "card": "#2A1C14", "text": "#F7E7DC", "accent": "#F0865C"},
    },
    "mint": {
        "name": "薄荷",
        "light": {"bg": "#EBF7F1", "card": "#FFFFFF", "text": "#10281F", "accent": "#178A66"},
        "dark": {"bg": "#081A15", "card": "#10291F", "text": "#DDF2E8", "accent": "#3FCB9C"},
    },
    "cocoa": {
        "name": "摩卡",
        "light": {"bg": "#F5EFE8", "card": "#FFFFFF", "text": "#2A1D13", "accent": "#8A5A32"},
        "dark": {"bg": "#150F0A", "card": "#221810", "text": "#F2E6D9", "accent": "#C48A5C"},
    },
}


def palette_ids() -> list[str]:
    return list(PALETTES)


def palette_name(palette: str) -> str:
    entry = PALETTES.get(str(palette or ""))
    if not entry:
        return PALETTES["sakura"]["name"]
    return str(entry["name"])


def is_hex_color(value: str) -> bool:
    text = str(value or "").strip()
    if len(text) not in (4, 7) or not text.startswith("#"):
        return False
    return all(ch in "0123456789abcdefABCDEF" for ch in text[1:])


def _to_rgb(value: str) -> tuple[int, int, int]:
    text = str(value or "").strip().lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6:
        return (0, 0, 0)
    try:
        return (int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))
    except ValueError:
        return (0, 0, 0)


def _to_hex(rgb: tuple[int, int, int]) -> str:
    return "#{:02X}{:02X}{:02X}".format(*(max(0, min(255, int(v))) for v in rgb))


def _mix(base: str, other: str, weight: float) -> str:
    """把 other 按 weight 混进 base；weight=0 只有 base，1 只有 other。"""
    weight = max(0.0, min(1.0, float(weight)))
    a = _to_rgb(base)
    b = _to_rgb(other)
    return _to_hex(
        tuple(a[i] + (b[i] - a[i]) * weight for i in range(3))  # type: ignore[arg-type]
    )


def derive_accent(accent: str, theme: str, base: dict[str, str]) -> dict[str, str]:
    """从一个强调色派生整套强调相关色，保证 hover / soft / hero 都不跑偏。"""
    if not is_hex_color(accent):
        return {}
    dark = str(theme or "").lower() == "dark"
    card = base.get("card", "#000000")
    black = "#000000"
    return {
        "accent": _to_hex(_to_rgb(accent)),
        "accent_hover": _mix(accent, "#FFFFFF" if dark else black, 0.16),
        "accent_soft": _mix(accent, card, 0.86 if dark else 0.90),
        "accent_border": _mix(accent, card, 0.62 if dark else 0.74),
        "hero_a": _mix(accent, black, 0.82),
        "hero_b": _mix(accent, black, 0.60),
        "hero_c": _mix(accent, black, 0.76),
    }


def _shadow(value: str, alpha: int) -> str:
    r, g, b = _to_rgb(value)
    return f"rgba({r}, {g}, {b}, {alpha})"


# 中性色阶：只给 bg / card / text / accent 四个锚点，其余按明暗关系推导，
# 保证每套配色的层次一致、文字对比度不塌。
def _light_tone(bg: str, card: str, text: str, accent: str) -> dict[str, str]:
    return {
        "card2": _mix(bg, card, 0.55),
        "input": _mix(bg, card, 0.72),
        "hover": _mix(bg, accent, 0.07),
        "border": _mix(bg, text, 0.12),
        "border_strong": _mix(bg, text, 0.20),
        "text2": _mix(text, bg, 0.30),
        "muted": _mix(text, bg, 0.50),
        "green": "#178A50",
        "green_soft": _mix(card, "#178A50", 0.12),
        "orange": "#B06A12",
        "orange_soft": _mix(card, "#B06A12", 0.15),
        "purple": "#7B4FD1",
        "purple_soft": _mix(card, "#7B4FD1", 0.12),
        "red": "#C92F45",
        "red_soft": _mix(card, "#C92F45", 0.10),
        "log_bg": _mix(text, "#000000", 0.55),
        "log_text": _mix(bg, text, 0.64),
        "log_border": _mix(bg, text, 0.28),
        "shadow": _shadow(_mix(text, "#000000", 0.55), 40),
        "toast": _mix(text, "#000000", 0.10),
        "toast_text": "#FFFFFF",
    }


def _dark_tone(bg: str, card: str, text: str, accent: str) -> dict[str, str]:
    return {
        "card2": _mix(bg, text, 0.10),
        "input": _mix(bg, text, 0.06),
        "hover": _mix(bg, text, 0.08),
        "border": _mix(bg, text, 0.14),
        "border_strong": _mix(bg, text, 0.22),
        "text2": _mix(text, bg, 0.26),
        "muted": _mix(text, bg, 0.40),
        "green": "#7FE0A8",
        "green_soft": _mix(bg, "#7FE0A8", 0.16),
        "orange": "#F2B35C",
        "orange_soft": _mix(bg, "#F2B35C", 0.18),
        "purple": "#C79BFF",
        "purple_soft": _mix(bg, "#C79BFF", 0.16),
        "red": "#FF6B81",
        "red_soft": _mix(bg, "#FF6B81", 0.16),
        "log_bg": _mix(bg, "#000000", 0.45),
        "log_text": _mix(text, bg, 0.22),
        "log_border": _mix(bg, text, 0.18),
        "shadow": "rgba(0, 0, 0, 90)",
        "toast": _mix(card, text, 0.10),
        "toast_text": "#FFFFFF",
    }


def clean_custom(custom: dict[str, str] | None) -> dict[str, str]:
    """只保留合法的背景 / 卡片 / 文字覆盖色，避免脏配置写进 QSS。"""
    if not isinstance(custom, dict):
        return {}
    result: dict[str, str] = {}
    for key in ("bg", "card", "text"):
        value = str(custom.get(key) or "").strip()
        if is_hex_color(value):
            result[key] = _to_hex(_to_rgb(value))
    return result


def _with_palette(
    base: dict[str, str],
    theme: str,
    palette: str,
    accent: str = "",
    custom: dict[str, str] | None = None,
) -> dict[str, str]:
    entry = PALETTES.get(str(palette or ""))
    merged = dict(base)
    overrides = (entry or {}).get(theme) or {}
    if overrides:
        merged.update(overrides)  # type: ignore[arg-type]
        tone = _dark_tone if str(theme).lower() == "dark" else _light_tone
        merged.update(
            tone(
                merged["bg"],
                merged["card"],
                merged["text"],
                merged["accent"],
            )
        )
        merged.update(derive_accent(merged["accent"], theme, merged))
    # 用户自定义的底色 / 卡片 / 文字优先于内置配色；锚点变了就把整套
    # 中性色重新推导一遍，否则卡片和文字会落在错误的明暗层级上。
    user_colors = clean_custom(custom)
    if any(key in user_colors for key in ("bg", "card", "text")):
        for key, value in user_colors.items():
            merged[key] = value
        tone = _dark_tone if str(theme).lower() == "dark" else _light_tone
        merged.update(
            tone(
                merged["bg"],
                merged["card"],
                merged["text"],
                merged["accent"],
            )
        )
        merged.update(derive_accent(merged["accent"], theme, merged))
    # 自定义强调色优先级最高：用户手动挑的颜色要盖过内置方案。
    merged.update(derive_accent(accent, theme, merged))
    return merged


def colors(
    theme: str | None = None,
    palette: str | None = None,
    accent: str | None = None,
) -> dict[str, str]:
    if theme is None and palette is None and accent is None:
        return _current_colors
    name = _current if theme is None else ("dark" if theme == "dark" else "light")
    base = DARK if name == "dark" else LIGHT
    return _with_palette(
        base,
        name,
        palette or _current_palette,
        _current_accent if accent is None else accent,
    )


def set_current(
    theme: str,
    palette: str | None = None,
    accent: str | None = None,
    custom: dict[str, str] | None = None,
) -> None:
    global _current, _current_colors, _current_palette, _current_accent
    global _current_custom
    _current = "dark" if theme == "dark" else "light"
    if palette is not None:
        _current_palette = palette if palette in PALETTES else "sakura"
    if accent is not None:
        _current_accent = accent if is_hex_color(accent) else ""
    _current_custom = clean_custom(custom) if custom is not None else {}
    _current_colors = _with_palette(
        DARK if _current == "dark" else LIGHT,
        _current,
        _current_palette,
        _current_accent,
        _current_custom,
    )


def current_palette() -> str:
    return _current_palette


def current_accent() -> str:
    return _current_accent


def current_custom() -> dict[str, str]:
    return dict(_current_custom)


def _surface(value: str, opacity: int) -> str:
    """把不透明的面板色换成带透明度的 rgba，让背景图透出来。"""
    weight = max(40, min(100, int(opacity)))
    if weight >= 100 or not str(value or "").startswith("#"):
        return value
    r, g, b = _to_rgb(value)
    return f"rgba({r},{g},{b},{int(255 * weight / 100)})"


def stylesheet(
    theme: str,
    palette: str | None = None,
    accent: str = "",
    surface: int = 100,
    custom: dict[str, str] | None = None,
) -> str:
    name = "dark" if theme == "dark" else "light"
    pal = palette if palette in PALETTES else "sakura"
    accent = accent if is_hex_color(accent) else ""
    custom_colors = clean_custom(custom)
    key = (
        name,
        pal,
        accent.lower(),
        int(surface),
        tuple(sorted(custom_colors.items())),
    )
    cached = _STYLE_CACHE.get(key)
    if cached is not None:
        set_current(name, pal, accent, custom_colors)
        return cached
    c = _with_palette(
        DARK if name == "dark" else LIGHT, name, pal, accent, custom_colors
    )
    set_current(name, pal, accent, custom_colors)
    # 面板类颜色按不透明度转成 rgba；#Root 底色保持不透明，
    # 否则背景图会和整个窗口一起变透明。
    if int(surface) < 100:
        c = dict(c)
        for color_key in (
            "card",
            "card2",
            "input",
            "hover",
            "toast",
            "log_bg",
            "hero_a",
            "hero_b",
            "hero_c",
        ):
            if color_key in c:
                c[color_key] = _surface(c[color_key], surface)
    result = f"""
* {{
    font-family: "Microsoft YaHei UI", "Segoe UI", "PingFang SC", sans-serif;
    font-size: 13px;
    outline: none;
}}
QWidget {{
    color: {c['text']};
}}
#Root {{
    background: {c['bg']};
    border: 1px solid {c['border_strong']};
}}
#TitleBar {{
    background: {c['card']};
    border-bottom: 1px solid {c['border']};
}}
#AppName {{
    font-size: 13px;
    font-weight: 800;
    color: {c['accent']};
}}
#AppTag {{
    font-size: 9px;
    font-weight: 600;
    color: {c['muted']};
    letter-spacing: 2px;
}}
#PageTitle {{
    font-size: 22px;
    font-weight: 700;
    color: {c['text']};
}}
#H1 {{
    font-size: 26px;
    font-weight: 800;
    color: {c['text']};
}}
#H2 {{
    font-size: 15px;
    font-weight: 700;
    color: {c['text']};
}}
#Muted {{
    color: {c['text2']};
}}
#Tiny {{
    color: {c['muted']};
    font-size: 11px;
}}
#HeroTitle {{
    color: #FFFFFF;
    font-size: 27px;
    font-weight: 800;
}}
#HeroSub {{
    color: rgba(255,255,255,194);
    font-size: 13px;
}}
#HeroPill {{
    color: #EAF7F0;
    background: rgba(255,255,255,33);
    border: 1px solid rgba(255,255,255,36);
    border-radius: 10px;
    padding: 3px 10px;
    font-size: 10px;
    font-weight: 700;
}}
#Hero {{
    border-radius: 16px;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
        stop:0 {c['hero_a']}, stop:0.52 {c['hero_b']}, stop:1 {c['hero_c']});
}}
#Card {{
    background: {c['card']};
    border: 1px solid {c['border']};
    border-radius: 13px;
}}
#SoftCard {{
    background: {c['card2']};
    border: 1px solid {c['border']};
    border-radius: 11px;
}}
#SoftCard[previewing="true"] {{
    background: {c['accent_soft']};
    border: 1px solid {c['accent']};
}}
#FeedbackRow {{
    background: {c['card2']};
    border: 1px solid {c['border']};
    border-radius: 10px;
}}
#FeedbackRow:hover {{
    background: {c['card']};
    border: 1px solid {c['accent']};
}}
#Divider {{
    background: {c['border']};
    min-height: 1px;
    max-height: 1px;
    border: none;
}}
QPushButton {{
    font-weight: 600;
}}
QPushButton#Primary {{
    background: {c['accent']};
    color: #FFFFFF;
    border: none;
    border-radius: 8px;
    padding: 9px 18px;
}}
QPushButton#Primary:hover {{
    background: {c['accent_hover']};
}}
QPushButton#Primary:pressed {{
    background: {c['accent']};
}}
QPushButton#Primary:disabled {{
    background: {c['border_strong']};
    color: {c['muted']};
}}
QPushButton#Secondary {{
    background: transparent;
    color: {c['text2']};
    border: 1px solid {c['border_strong']};
    border-radius: 8px;
    padding: 8px 15px;
}}
QPushButton#Secondary:hover {{
    background: {c['hover']};
    color: {c['text']};
    border-color: {c['accent_border']};
}}
QPushButton#Soft {{
    background: {c['accent_soft']};
    color: {c['accent']};
    border: none;
    border-radius: 8px;
    padding: 8px 14px;
}}
QPushButton#Soft:hover {{
    background: {c['accent_border']};
}}
QPushButton#Ghost {{
    background: transparent;
    color: {c['text2']};
    border: none;
    border-radius: 8px;
    padding: 7px 10px;
}}
QPushButton#Ghost:hover {{
    background: {c['hover']};
    color: {c['text']};
}}
QPushButton#Danger {{
    background: {c['red_soft']};
    color: {c['red']};
    border: none;
    border-radius: 8px;
    padding: 8px 14px;
}}
QPushButton#Danger:hover {{
    background: {c['red']};
    color: #FFFFFF;
}}
QPushButton#Secondary:disabled {{
    background: transparent;
    color: {c['muted']};
    border-color: {c['border']};
}}
QPushButton#Soft:disabled {{
    background: {c['card2']};
    color: {c['muted']};
}}
QPushButton#Ghost:disabled {{
    background: transparent;
    color: {c['muted']};
}}
QPushButton#Danger:disabled {{
    background: {c['card2']};
    color: {c['muted']};
}}
QPushButton#Nav {{
    background: transparent;
    border: none;
    border-radius: 8px;
    padding: 0 14px;
    color: {c['text2']};
    font-size: 13px;
    font-weight: 600;
}}
QPushButton#Nav:hover {{
    background: {c['hover']};
    color: {c['text']};
}}
QPushButton#WinBtn, QPushButton#CloseBtn {{
    background: transparent;
    border: none;
    border-radius: 7px;
    padding: 0;
}}
QPushButton#WinBtn:hover {{
    background: {c['hover']};
}}
QPushButton#CloseBtn:hover {{
    background: #E5484D;
}}
QPushButton#IconBtn {{
    background: transparent;
    border: none;
    border-radius: 8px;
    padding: 0;
}}
QPushButton#IconBtn:hover {{
    background: {c['hover']};
}}
QPushButton#SkinAction {{
    background: transparent;
    border: 1px solid {c['border']};
    border-radius: 8px;
    padding: 0;
}}
QPushButton#SkinAction:hover {{
    background: {c['hover']};
    border-color: {c['accent']};
}}
QPushButton#Launch {{
    background: #FFFFFF;
    color: #3A0F1C;
    border: none;
    border-radius: 10px;
    padding: 0 22px;
    font-size: 14px;
    font-weight: 800;
}}
QPushButton#Launch:hover {{
    background: #FFE3EA;
}}
QPushButton#Launch:disabled {{
    background: rgba(255,255,255,140);
    color: rgba(58,15,28,140);
}}
QLineEdit, QComboBox, QSpinBox {{
    background: {c['input']};
    color: {c['text']};
    border: 1px solid {c['border']};
    border-radius: 8px;
    padding: 8px 10px;
    selection-background-color: {c['accent']};
    selection-color: #FFFFFF;
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus {{
    border: 1px solid {c['accent']};
    background: {c['card']};
}}
QLineEdit:disabled {{
    color: {c['muted']};
}}
QComboBox {{
    padding-right: 28px;
}}
QComboBox::drop-down {{
    border: none;
    width: 26px;
}}
QComboBox#ChoiceCombo {{
    padding-right: 40px;
}}
QComboBox#ChoiceCombo::drop-down {{
    border: none;
    width: 32px;
}}
QComboBox#ChoiceCombo::down-arrow {{
    image: none;
    width: 0;
    height: 0;
}}
QComboBox QAbstractItemView {{
    background: {c['card']};
    color: {c['text']};
    border: 1px solid {c['border_strong']};
    border-radius: 8px;
    padding: 5px;
    selection-background-color: {c['accent_soft']};
    selection-color: {c['accent']};
    outline: none;
}}
QScrollArea {{
    border: none;
    background: transparent;
}}
QScrollArea > QWidget#qt_scrollarea_viewport {{
    background: transparent;
}}
QScrollArea > QWidget > QWidget {{
    background: transparent;
}}
QStackedWidget#Pages, QStackedWidget#Pages > QWidget {{
    background: transparent;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 10px;
    margin: 2px;
}}
QScrollBar::handle:vertical {{
    background: {c['border_strong']};
    border-radius: 4px;
    min-height: 32px;
}}
QScrollBar::handle:vertical:hover {{
    background: {c['muted']};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0;
}}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 10px;
}}
QScrollBar::handle:horizontal {{
    background: {c['border_strong']};
    border-radius: 4px;
    min-width: 32px;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0;
}}
QProgressBar {{
    background: {c['input']};
    border: none;
    border-radius: 4px;
    height: 8px;
    text-align: center;
    color: transparent;
}}
QProgressBar::chunk {{
    background: {c['accent']};
    border-radius: 4px;
}}
QSlider {{
    min-height: 26px;
}}
QSlider::groove:horizontal {{
    height: 8px;
    background: {c['border']};
    border-radius: 4px;
}}
QSlider::sub-page:horizontal {{
    background: {c['accent']};
    border-radius: 4px;
}}
QSlider::handle:horizontal {{
    background: #FFFFFF;
    border: 2px solid {c['accent']};
    width: 20px;
    height: 20px;
    margin: -8px 0;
    border-radius: 12px;
}}
QSlider::handle:horizontal:hover {{
    background: {c['accent_soft']};
    border-color: {c['accent_hover']};
}}
QSlider::handle:horizontal:pressed {{
    background: {c['accent']};
    border-color: {c['accent_hover']};
}}
QPlainTextEdit, QTextEdit {{
    background: {c['log_bg']};
    color: {c['log_text']};
    border: 1px solid {c['log_border']};
    border-radius: 9px;
    padding: 8px;
    font-family: "Cascadia Mono", "Consolas", "Microsoft YaHei UI", monospace;
    font-size: 12px;
    selection-background-color: #2F4A7A;
}}
QPlainTextEdit#SoftLog {{
    background: {c['input']};
    color: {c['text2']};
    border: 1px solid {c['border']};
}}
QLabel[badge="green"], QLabel[badge="release"] {{
    background: {c['green_soft']};
    color: {c['green']};
    border-radius: 6px;
    padding: 2px 7px;
    font-size: 10px;
    font-weight: 700;
}}
QLabel[badge="orange"], QLabel[badge="snapshot"] {{
    background: {c['orange_soft']};
    color: {c['orange']};
    border-radius: 6px;
    padding: 2px 7px;
    font-size: 10px;
    font-weight: 700;
}}
QLabel[badge="purple"], QLabel[badge="loader"] {{
    background: {c['purple_soft']};
    color: {c['purple']};
    border-radius: 6px;
    padding: 2px 7px;
    font-size: 10px;
    font-weight: 700;
}}
QLabel[badge="blue"] {{
    background: {c['accent_soft']};
    color: {c['accent']};
    border-radius: 6px;
    padding: 2px 7px;
    font-size: 10px;
    font-weight: 700;
}}
QLabel[badge="red"] {{
    background: {c['red_soft']};
    color: {c['red']};
    border-radius: 6px;
    padding: 2px 7px;
    font-size: 10px;
    font-weight: 700;
}}
QLabel[badge="gray"] {{
    background: {c['hover']};
    color: {c['text2']};
    border-radius: 6px;
    padding: 2px 7px;
    font-size: 10px;
    font-weight: 700;
}}
QFrame#SelectRow {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 10px;
}}
QFrame#SelectRow:hover {{
    background: {c['hover']};
}}
QFrame#SelectRow[selected="true"] {{
    background: {c['accent_soft']};
    border: 1px solid {c['accent_border']};
}}
QFrame#SegmentBox {{
    background: {c['input']};
    border: 1px solid {c['border']};
    border-radius: 9px;
}}
QPushButton#Segment {{
    background: transparent;
    border: none;
    border-radius: 7px;
    padding: 5px 12px;
    color: {c['text2']};
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#Segment:hover {{
    color: {c['text']};
}}
QPushButton#Segment:checked {{
    background: {c['card']};
    color: {c['text']};
    border: 1px solid {c['border']};
}}
#StatusBar {{
    background: {c['card']};
    border-top: 1px solid {c['border']};
}}
#StatusText {{
    color: {c['text2']};
    font-size: 11px;
}}
#StatusStrong {{
    color: {c['text']};
    font-size: 11px;
    font-weight: 600;
}}
#LogPanel {{
    background: {c['card']};
    border-top: 1px solid {c['border']};
}}
#AccountChip {{
    background: {c['card2']};
    border: 1px solid {c['border']};
    border-radius: 9px;
}}
#AccountChip:hover {{
    border-color: {c['accent_border']};
    background: {c['accent_soft']};
}}
#DownloadChip {{
    background: {c['card2']};
    border: 1px solid {c['border']};
    border-radius: 10px;
}}
#DownloadChip:hover {{
    border-color: {c['accent_border']};
    background: {c['accent_soft']};
}}
#DownloadChip[state="success"] {{
    border-color: {c['green']};
}}
#DownloadChip[state="error"], #DownloadChip[state="cancelled"] {{
    border-color: {c['orange']};
}}
QProgressBar#ChipProgress {{
    background: {c['border']};
    border: none;
    border-radius: 2px;
    height: 3px;
}}
QProgressBar#ChipProgress::chunk {{
    background: {c['accent']};
    border-radius: 2px;
}}
#DialogCard {{
    background: {c['card']};
    border: 1px solid {c['border_strong']};
    border-radius: 15px;
}}
#DialogTitle {{
    font-size: 17px;
    font-weight: 700;
    color: {c['text']};
}}
#DialogText {{
    color: {c['text2']};
    font-size: 13px;
}}
#Toast {{
    background: {c['toast']};
    color: {c['toast_text']};
    border-radius: 10px;
    padding: 10px 16px;
    font-size: 12px;
    font-weight: 600;
}}
#SegLabel {{
    color: {c['muted']};
    font-size: 11px;
    font-weight: 600;
}}
QToolTip {{
    background: {c['toast']};
    color: {c['toast_text']};
    border: none;
    border-radius: 6px;
    padding: 5px 8px;
    font-size: 11px;
}}
QCheckBox {{
    spacing: 7px;
    color: {c['text2']};
}}
QMenu {{
    background: {c['card']};
    color: {c['text']};
    border: 1px solid {c['border_strong']};
    border-radius: 8px;
    padding: 4px;
}}
QMenu::item {{
    padding: 6px 18px;
    border-radius: 6px;
}}
QMenu::item:selected {{
    background: {c['accent_soft']};
    color: {c['accent']};
}}
"""
    _STYLE_CACHE[key] = result
    # 设置页拖动时可能连续生成多份 QSS；只留最近几份，避免常驻内存膨胀。
    while len(_STYLE_CACHE) > 8:
        _STYLE_CACHE.pop(next(iter(_STYLE_CACHE)))
    return result
