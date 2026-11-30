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
_current_surface = 100


# 个性化配色：在 LIGHT / DARK 底色上替换强调色与主视觉色，
# 其余中性色沿用原调色板，保证对比度和可读性不跑偏。
PALETTES: dict[str, dict[str, dict[str, str] | str]] = {
    "sakura": {"name": "樱花", "light": {}, "dark": {}},
    "midnight": {
        "name": "暗夜",
        "light": {
            "accent": "#3B5BD9",
            "accent_hover": "#2E4AC0",
            "accent_soft": "#E9EEFD",
            "accent_border": "#C3D0F8",
            "hero_a": "#0B1030",
            "hero_b": "#152056",
            "hero_c": "#101A3A",
        },
        "dark": {
            "accent": "#6E8CF7",
            "accent_hover": "#8AA4FF",
            "accent_soft": "#18213F",
            "accent_border": "#2C3C6E",
            "hero_a": "#0A1029",
            "hero_b": "#14204A",
            "hero_c": "#0C1533",
        },
    },
    "ocean": {
        "name": "深海",
        "light": {
            "accent": "#0E7C86",
            "accent_hover": "#0A646D",
            "accent_soft": "#E2F6F7",
            "accent_border": "#B7E4E7",
            "hero_a": "#052B33",
            "hero_b": "#0A4C55",
            "hero_c": "#04323C",
        },
        "dark": {
            "accent": "#38C8D4",
            "accent_hover": "#55DCE7",
            "accent_soft": "#0D2E36",
            "accent_border": "#1A4A56",
            "hero_a": "#04222A",
            "hero_b": "#073E48",
            "hero_c": "#04303A",
        },
    },
    "forest": {
        "name": "森林",
        "light": {
            "accent": "#2E7D46",
            "accent_hover": "#256639",
            "accent_soft": "#E7F5EB",
            "accent_border": "#BFE3C9",
            "hero_a": "#0D2415",
            "hero_b": "#174525",
            "hero_c": "#0E2C1A",
        },
        "dark": {
            "accent": "#63C97F",
            "accent_hover": "#7FD998",
            "accent_soft": "#14301C",
            "accent_border": "#265038",
            "hero_a": "#0A1D11",
            "hero_b": "#12381F",
            "hero_c": "#0B2515",
        },
    },
    "amber": {
        "name": "琥珀",
        "light": {
            "accent": "#B7711A",
            "accent_hover": "#9A5C12",
            "accent_soft": "#FDF1DF",
            "accent_border": "#F2D8AE",
            "hero_a": "#2B1B06",
            "hero_b": "#4D3110",
            "hero_c": "#2A1D0A",
        },
        "dark": {
            "accent": "#F0A83C",
            "accent_hover": "#FFBE5C",
            "accent_soft": "#33240D",
            "accent_border": "#5A3D17",
            "hero_a": "#231703",
            "hero_b": "#3E2A0C",
            "hero_c": "#261A07",
        },
    },
    "mono": {
        "name": "素白",
        "light": {
            "accent": "#3A3A3A",
            "accent_hover": "#242424",
            "accent_soft": "#F0F0F0",
            "accent_border": "#D8D8D8",
            "hero_a": "#1A1A1A",
            "hero_b": "#2E2E2E",
            "hero_c": "#202020",
        },
        "dark": {
            "accent": "#D5D5D5",
            "accent_hover": "#ECECEC",
            "accent_soft": "#2A2A2A",
            "accent_border": "#454545",
            "hero_a": "#151515",
            "hero_b": "#2A2A2A",
            "hero_c": "#1C1C1C",
        },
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


def _with_palette(
    base: dict[str, str], theme: str, palette: str, accent: str = ""
) -> dict[str, str]:
    entry = PALETTES.get(str(palette or ""))
    merged = dict(base)
    if entry:
        overrides = entry.get(theme) or {}
        merged.update(overrides)  # type: ignore[arg-type]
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
    theme: str, palette: str | None = None, accent: str | None = None
) -> None:
    global _current, _current_colors, _current_palette, _current_accent
    _current = "dark" if theme == "dark" else "light"
    if palette is not None:
        _current_palette = palette if palette in PALETTES else "sakura"
    if accent is not None:
        _current_accent = accent if is_hex_color(accent) else ""
    _current_colors = _with_palette(
        DARK if _current == "dark" else LIGHT,
        _current,
        _current_palette,
        _current_accent,
    )


def current_palette() -> str:
    return _current_palette


def current_accent() -> str:
    return _current_accent


def _surface(value: str, opacity: int) -> str:
    """把不透明的面板色换成带透明度的 rgba，让背景图透出来。"""
    weight = max(40, min(100, int(opacity)))
    if weight >= 100 or not str(value or "").startswith("#"):
        return value
    r, g, b = _to_rgb(value)
    return f"rgba({r},{g},{b},{int(255 * weight / 100)})"


def stylesheet(
    theme: str, palette: str | None = None, accent: str = "", surface: int = 100
) -> str:
    c = colors(theme, palette, accent)
    set_current(theme, palette, accent)
    # 面板类颜色按不透明度转成 rgba；#Root 底色保持不透明，
    # 否则背景图会和整个窗口一起变透明。
    if int(surface) < 100:
        c = dict(c)
        for key in (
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
            if key in c:
                c[key] = _surface(c[key], surface)
    return f"""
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
QSlider::groove:horizontal {{
    height: 5px;
    background: {c['border']};
    border-radius: 3px;
}}
QSlider::sub-page:horizontal {{
    background: {c['accent']};
    border-radius: 3px;
}}
QSlider::handle:horizontal {{
    background: #FFFFFF;
    border: 2px solid {c['accent']};
    width: 15px;
    height: 15px;
    margin: -6px 0;
    border-radius: 9px;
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
