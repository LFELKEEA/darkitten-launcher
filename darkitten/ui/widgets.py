from __future__ import annotations

import math
import random
import time
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QRadialGradient,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QButtonGroup,
    QComboBox,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..developer import developer_mode
from ..versions import LOADER_COLORS, VersionSummary
from . import icons, theme


def local_transfer_paths(mime) -> list[Path]:
    """从拖拽数据里取出可导入的本地文件与文件夹。"""
    if mime is None or not mime.hasUrls():
        return []
    accepted_suffixes = (".zip", ".dklpack", ".mrpack", ".jar", ".litemod")
    accepted_disabled = (".jar.disabled", ".litemod.disabled")
    paths: list[Path] = []
    seen: set[str] = set()
    for url in mime.urls():
        if not url.isLocalFile():
            continue
        path = Path(url.toLocalFile())
        lowered = path.name.lower()
        try:
            if path.is_dir():
                pass
            elif path.is_file() and (
                path.suffix.lower() in accepted_suffixes
                or lowered.endswith(accepted_disabled)
            ):
                pass
            else:
                continue
        except OSError:
            continue
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        paths.append(path)
    return paths


def local_archive_paths(mime) -> list[Path]:
    """从拖拽数据里挑出本地 .zip / .dklpack / .mrpack 文件。"""
    if mime is None or not mime.hasUrls():
        return []
    paths: list[Path] = []
    seen: set[str] = set()
    for url in mime.urls():
        if not url.isLocalFile():
            continue
        path = Path(url.toLocalFile())
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        if path.suffix.lower() not in (".zip", ".dklpack", ".mrpack"):
            continue
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        paths.append(path)
    return paths


TEXT_ROLE = Qt.WA_TransparentForMouseEvents
_THEMED_ICON_BUTTONS: list[QPushButton] = []


def colors() -> dict[str, str]:
    return theme.colors()


def repolish(widget: QWidget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


def transparent_children(widget: QWidget) -> None:
    for child in widget.findChildren(QWidget):
        child.setAttribute(Qt.WA_TransparentForMouseEvents, True)


def icon_button(
    name: str,
    tooltip: str,
    color: str | None = None,
    size: int = 32,
    icon_size: int = 17,
    parent: QWidget | None = None,
) -> QPushButton:
    button = QPushButton(parent)
    button.setObjectName("IconBtn")
    button.setFixedSize(size, size)
    button.setCursor(Qt.PointingHandCursor)
    button.setToolTip(tooltip)
    c = color or colors()["text2"]
    button.setIcon(icons.icon(name, c, icon_size))
    button.setIconSize(QSize(icon_size, icon_size))
    try:
        button._darkitten_icon_spec = (name, color, icon_size)  # type: ignore[attr-defined]
    except Exception:
        pass
    _THEMED_ICON_BUTTONS.append(button)
    return button


def refresh_themed_icons() -> None:
    c = colors()
    alive: list[QPushButton] = []
    for button in _THEMED_ICON_BUTTONS:
        try:
            spec = getattr(button, "_darkitten_icon_spec", None)
            if not spec:
                continue
            name, color, size = spec
            button.setIcon(icons.icon(name, color or c["text2"], size))
            alive.append(button)
        except (RuntimeError, ReferenceError):
            continue
    _THEMED_ICON_BUTTONS[:] = alive


def badge(text: str, kind: str = "gray") -> QLabel:
    label = QLabel(text)
    label.setProperty("badge", kind)
    label.setAlignment(Qt.AlignCenter)
    label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
    return label


def tiny(text: str = "") -> QLabel:
    label = QLabel(text)
    label.setObjectName("Tiny")
    label.setWordWrap(True)
    return label


class ElidedLabel(QLabel):
    """按可用宽度省略文字的标签，窄栏里不会把字硬裁掉。"""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = ""
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setText(text)

    def setText(self, text: str) -> None:
        self._full_text = " ".join(str(text or "").split())
        self._refresh()

    def full_text(self) -> str:
        return self._full_text

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refresh()

    def _refresh(self) -> None:
        width = self.contentsRect().width()
        if width <= 0:
            QLabel.setText(self, self._full_text)
            return
        elided = self.fontMetrics().elidedText(
            self._full_text, Qt.ElideRight, width
        )
        if QLabel.text(self) != elided:
            QLabel.setText(self, elided)


def hline() -> QFrame:
    line = QFrame()
    line.setObjectName("Divider")
    line.setFrameShape(QFrame.NoFrame)
    line.setFixedHeight(1)
    return line


class Card(QFrame):
    def __init__(self, parent: QWidget | None = None, soft: bool = False) -> None:
        super().__init__(parent)
        self.setObjectName("SoftCard" if soft else "Card")
        self.setAttribute(Qt.WA_StyledBackground, True)


class NavButton(QPushButton):
    def __init__(
        self, text: str, icon_name: str, accent: str, parent: QWidget | None = None
    ) -> None:
        super().__init__(text, parent)
        self.setObjectName("Nav")
        self._icon_name = icon_name
        self._accent = accent
        self._active = False
        self._density = 0
        self.setCheckable(False)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(34)
        self.setIconSize(QSize(16, 16))
        self.set_active(False)

    def set_density(self, level: int) -> None:
        """切换左右内边距档位：0 常规、1 紧凑、2 最紧凑、3 贴身。

        窗口窄到常规内边距装不下全部标签时逐级收窄，
        保证标签始终按完整文字排版，而不是被按钮边界裁掉。
        第 3 档只在「必须保住左上角品牌」的窄窗口使用。
        """
        level = max(0, min(3, int(level)))
        if level == self._density:
            return
        self._density = level
        self._refresh_style()

    def set_active(self, active: bool) -> None:
        self._active = active
        c = colors()
        # 强调色可能在运行中被改过（设置页的配色按钮），每次都按当前配色取，
        # 否则选中态会停留在旧颜色上。
        self._accent = c["accent"]
        icon_color = self._accent if active else c["text2"]
        self.setIcon(icons.icon(self._icon_name, icon_color, 16))
        self._refresh_style()

    def _refresh_style(self) -> None:
        padding = (
            "",
            "padding: 0 10px;",
            "padding: 0 6px;",
            "padding: 0 4px;",
        )[self._density]
        if self._active:
            tint = QColor(self._accent)
            self.setStyleSheet(
                f"QPushButton#Nav {{ {padding} background: rgba({tint.red()},"
                f"{tint.green()},{tint.blue()},30); color: {self._accent}; }}"
                f"QPushButton#Nav:hover {{ background: rgba({tint.red()},"
                f"{tint.green()},{tint.blue()},46); color: {self._accent}; }}"
            )
        elif padding:
            self.setStyleSheet(f"QPushButton#Nav {{ {padding} }}")
        else:
            self.setStyleSheet("")


class Switch(QAbstractButton):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(40, 22)
        self._hover = False

    def enterEvent(self, event: QEvent) -> None:
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        c = colors()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        checked = self.isChecked()
        track = QRectF(1, 2, 38, 18)
        p.setPen(Qt.NoPen)
        if checked:
            color = QColor(c["accent"])
            if self._hover:
                color = color.lighter(110)
            p.setBrush(color)
        else:
            p.setBrush(QColor(c["border_strong"] if not self._hover else c["muted"]))
        p.drawRoundedRect(track, 9, 9)

        knob_x = 20 if checked else 3
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(QRectF(knob_x, 4, 14, 14))
        p.end()


class ChoiceComboBox(QComboBox):
    """可自由输入的选择框。

    输入框始终可编辑，右侧箭头是一个专门的展开按钮：左键点箭头打开
    常用值清单，左键点条目即可填入。手动输入的内容不会写回清单，
    滚轮也只滚动页面，不会误改选项。
    """

    ARROW_WIDTH = 32

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ChoiceCombo")
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.NoInsert)
        self.setMaxVisibleItems(18)
        self.setCompleter(None)
        self.setMouseTracking(True)
        self._arrow_hover = False
        edit = self.lineEdit()
        if edit is not None:
            edit.setPlaceholderText("选常用值，或直接输入自定义值")
            edit.setCursor(Qt.IBeamCursor)
            edit.setToolTip("可以直接输入；点右侧按钮展开常用值清单")
            edit.installEventFilter(self)
        self.setToolTip("可以直接输入；点右侧按钮展开常用值清单")

    def _arrow_rect(self) -> QRectF:
        return QRectF(
            self.width() - self.ARROW_WIDTH,
            1,
            self.ARROW_WIDTH - 1,
            self.height() - 2,
        )

    def eventFilter(self, obj, event) -> bool:
        if (
            obj is self.lineEdit()
            and event.type() == QEvent.Enter
            and self._arrow_hover
        ):
            self._arrow_hover = False
            self.update()
        return super().eventFilter(obj, event)

    def mouseMoveEvent(self, event) -> None:
        hover = self._arrow_rect().contains(event.position())
        if hover != self._arrow_hover:
            self._arrow_hover = hover
            self.setCursor(
                Qt.PointingHandCursor if hover else Qt.ArrowCursor
            )
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        if self._arrow_hover:
            self._arrow_hover = False
            self.setCursor(Qt.ArrowCursor)
            self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        c = colors()
        rect = self._arrow_rect()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        if self._arrow_hover:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(c["accent_soft"]))
            painter.drawRoundedRect(
                rect.adjusted(2, 3, -3, -3), 6, 6
            )
        painter.setPen(QPen(QColor(c["border_strong"]), 1))
        painter.drawLine(
            QPointF(rect.left() - 2, rect.top() + 6),
            QPointF(rect.left() - 2, rect.bottom() - 6),
        )
        pen = QPen(QColor(c["text"] if self._arrow_hover else c["muted"]), 1.8)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        cx = rect.center().x() - 1
        cy = rect.center().y()
        path = QPainterPath()
        path.moveTo(cx - 4, cy - 2)
        path.lineTo(cx, cy + 2)
        path.lineTo(cx + 4, cy - 2)
        painter.drawPath(path)
        painter.end()

    def wheelEvent(self, event) -> None:
        event.ignore()


class NoWheelSpinBox(QSpinBox):
    """滚轮只滚动页面，不改数值。"""

    def wheelEvent(self, event) -> None:
        event.ignore()


class SegmentedControl(QWidget):
    changed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # 高度只按按钮内容计算。默认策略下如果所在布局有富余空间，
        # 整个分段控件会被垂直拉伸，按钮跟着变得又粗又高。
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self._buttons: dict[str, QPushButton] = {}
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._current = ""

        self.box = QFrame()
        self.box.setObjectName("SegmentBox")
        self.box.setAttribute(Qt.WA_StyledBackground, True)
        self._layout = QHBoxLayout(self.box)
        self._layout.setContentsMargins(2, 2, 2, 2)
        self._layout.setSpacing(2)
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.box)

    @staticmethod
    def _fit_button(button: QPushButton) -> None:
        """保证分段按钮至少能完整放下标签，避免被布局挤成少一个字。"""
        button.ensurePolished()
        text_width = button.fontMetrics().horizontalAdvance(button.text())
        button.setMinimumWidth(max(56, text_width + 30))

    def add_item(self, text: str, value: str) -> None:
        button = QPushButton(text)
        button.setObjectName("Segment")
        button.setCheckable(True)
        button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(lambda _=False, v=value: self._on_click(v))
        self._group.addButton(button)
        self._layout.addWidget(button)
        self._fit_button(button)
        # 用按钮数量判断是否首个条目：空字符串也是合法取值（例如「原版」）。
        if not self._buttons:
            button.setChecked(True)
            self._current = value
        self._buttons[value] = button

    def _on_click(self, value: str) -> None:
        if value != self._current:
            self._current = value
            self.changed.emit(value)

    def set_value(self, value: str, emit: bool = False) -> None:
        button = self._buttons.get(value)
        if not button:
            return
        button.setChecked(True)
        if value != self._current:
            self._current = value
            if emit:
                self.changed.emit(value)

    def set_item_text(self, value: str, text: str) -> None:
        button = self._buttons.get(value)
        if button is not None:
            button.setText(text)
            self._fit_button(button)

    def current(self) -> str:
        return self._current


class Avatar(QWidget):
    def __init__(self, size: int = 52, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size, size)
        self._pixmap = icons.skin_face_pixmap(max(24, size - 4))

    def refresh(self) -> None:
        self._pixmap = icons.skin_face_pixmap(max(24, self._size - 4))
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(0.5, 0.5, self._size - 1, self._size - 1), 11, 11)
        p.setClipPath(path)

        p.fillRect(self.rect(), QColor(colors()["accent"]).darker(150))
        if self._pixmap.isNull():
            p.setPen(QColor(colors()["text"]))
            p.drawText(self.rect(), Qt.AlignCenter, "?")
        else:
            offset = (self._size - self._pixmap.width()) / 2.0
            p.drawPixmap(QPointF(offset, offset), self._pixmap)
        p.setClipping(False)

        c = colors()
        p.setPen(QPen(QColor(c["border_strong"]), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(
            QRectF(0.5, 0.5, self._size - 1, self._size - 1), 11, 11
        )
        p.end()


class GrassLogo(QWidget):
    def __init__(self, size: int = 36, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size, size)
        self._pixmap = icons.logo_pixmap(size)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.drawPixmap(0, 0, self._pixmap)
        p.end()


OC_MENU_HOLD_SECONDS = 0.55


def _open_oc_menu(widget: QWidget) -> None:
    window = widget.window()
    opener = getattr(window, "open_oc_menu", None)
    if callable(opener):
        try:
            opener(QCursor.pos())
        except RuntimeError:
            pass


def _open_oc_chat(widget: QWidget) -> None:
    window = widget.window()
    opener = getattr(window, "open_oc_chat", None)
    if callable(opener):
        try:
            opener()
        except RuntimeError:
            pass


class ChibiCompanion(QWidget):
    """页头里的 Q 版 OC 头像：左键戳一戳，右键对话，右键长按打开菜单。"""

    clicked = Signal(str)

    PHRASES = {
        "home": ("欢迎回来", "今天也一起玩吗", "摸头要收费", "猫猫在看着你"),
        "download": ("要哪个版本？本喵去叼", "下载源盯紧了", "别催，喵在排队", "仓库好大…"),
        "loaders": ("Fabric 还是 Forge？", "加载器是猫窝的骨架", "绑定好就能出发", "别让两个加载器抢同一只猫"),
        "mods": ("前置装了吗？", "这个模组会咬人吗", "抽屉还有空位", "又装新玩具？"),
        "packs": ("衣橱要换季了吗", "这套贴图真好看", "材质包别塞太满", "换身衣服给世界看看"),
        "skin": ("换件衣服给本喵看", "转一圈看看嘛", "64×64 的像素魔法", "这套很适合你"),
        "room": ("房间号给本喵", "朋友来了就开门", "樱花隧道启动！", "联机要一起玩"),
        "server": ("服务器由本喵看家", "插件别打架", "内存给够了吗", "开服，冲！"),
        "assistant": ("种子给我，本喵去算", "指令别写错哦", "附魔预测要开 clientcommands", "MC百科也能查"),
        "settings": ("这里是猫猫的窝", "别把本喵调坏了", "设置要乖乖保存", "喜好都记下了"),
    }

    DEVELOPER_PHRASES = {
        "home": (
            "开发者大人，今天要修几个 bug？",
            "收件箱闪起来了，要看看吗？",
            "猫猫把反馈都叼回来了",
            "先喝口水，再继续改代码吧",
        ),
        "download": (
            "开发者大人，下载速度还要再压吗？",
            "猫猫盯着连接复用和分段",
            "这轮吞吐量合格吗？",
            "别在发布前改坏下载器哦",
        ),
        "loaders": (
            "开发者大人，加载器绑定图要画吗？",
            "先确认父版本，再换加载器",
            "Fabric 与 Forge 的日志分开看了吗？",
            "版本继承链别绕成毛线球",
        ),
        "mods": (
            "开发者大人，前置依赖报告写好了",
            "这个模组又在告状",
            "猫猫帮你翻日志，你改代码",
            "要复现哪个加载器的问题？",
        ),
        "packs": (
            "开发者大人，pack.mcmeta 校验过了",
            "禁用目录用的是 .dkl-disabled",
            "材质包 ZIP 别拆散，游戏要直接读",
            "要检查 pack_format 跨版本兼容吗？",
        ),
        "skin": (
            "开发者大人，皮肤渲染检查完毕",
            "转一圈看看贴图有没有歪",
            "模型中心和命中区域都对齐了",
            "这套皮肤适合写进测试用例",
        ),
        "room": (
            "开发者大人，樱花隧道日志在这",
            "Smart App Control 又拦东西了吗？",
            "猫猫守住房主，你去看堆栈",
            "穿透失败的话，先看节点和签名",
        ),
        "server": (
            "开发者大人，世界数据猫猫看好了",
            "插件日志要一起翻吗？",
            "服务端能安全停，放心发布",
            "猫猫看家，你去改代码",
        ),
        "assistant": (
            "开发者大人，算法和 Java 对齐了吗？",
            "种子和结构候选的公式别写反",
            "命令方块链的朝向检查过了吗？",
            "AI 接口的 Key 别提交进仓库",
        ),
        "settings": (
            "开发者大人，配置已经收好",
            "别把调试开关忘在发布版里",
            "邮箱和账户条件都匹配了",
            "开发者模式只对 LFELKEEA 开放",
        ),
    }

    def __init__(
        self,
        size: int = 58,
        context: str = "home",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._size = size
        self._context = context
        self.setFixedSize(size, size)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("左键戳一戳 · 右键对话 · 右键长按菜单")
        self._pixmap = icons.chibi_face_pixmap(size * 3)
        self._hover = False
        self._press = False
        self._hold = 0.0
        self._hold_started = 0.0
        self._hold_active = False
        self._hold_fired = False
        self._hold_timer = QTimer(self)
        self._hold_timer.setInterval(16)
        self._hold_timer.timeout.connect(self._hold_tick)
        self._click_at = -10.0
        self._phrase = ""
        self._particles: list[dict[str, float | str]] = []
        self._last_tick = time.monotonic()
        self._bubble: QLabel | None = None
        self._bubble_timer = QTimer(self)
        self._bubble_timer.setSingleShot(True)
        self._bubble_timer.timeout.connect(self._hide_bubble)
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    def enterEvent(self, event) -> None:
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hover = False
        self._cancel_hold()
        self.update()
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:
        self._cancel_hold()
        self._hide_bubble()
        super().hideEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._press = True
            event.accept()
            return
        if event.button() == Qt.RightButton:
            self._begin_hold()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self._press:
            self._press = False
            if self.rect().contains(event.position().toPoint()):
                self._poke()
                event.accept()
                return
        if event.button() == Qt.RightButton:
            was_active = self._hold_active
            fired = self._hold_fired
            self._cancel_hold()
            if was_active and not fired:
                _open_oc_chat(self)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event) -> None:
        event.accept()

    def _begin_hold(self) -> None:
        self._hold_active = True
        self._hold_fired = False
        self._hold_started = time.monotonic()
        self._hold = 0.0
        self._hold_timer.start()
        self.update()

    def _cancel_hold(self) -> None:
        if not self._hold_active and self._hold <= 0.0:
            return
        self._hold_active = False
        self._hold_fired = False
        self._hold = 0.0
        self._hold_timer.stop()
        self.update()

    def _hold_tick(self) -> None:
        if not self._hold_active:
            self._hold_timer.stop()
            return
        elapsed = time.monotonic() - self._hold_started
        self._hold = min(1.0, elapsed / OC_MENU_HOLD_SECONDS)
        self.update()
        if self._hold >= 1.0 and not self._hold_fired:
            self._hold_fired = True
            self._hold_active = False
            self._hold_timer.stop()
            self._hold = 0.0
            self.update()
            _open_oc_menu(self)

    def _poke(self) -> None:
        now = time.monotonic()
        self._click_at = now
        if developer_mode():
            phrases = self.DEVELOPER_PHRASES.get(
                self._context, self.DEVELOPER_PHRASES["home"]
            )
        else:
            phrases = self.PHRASES.get(self._context, self.PHRASES["home"])
        self._phrase = random.choice(phrases)
        radius = self._size * 0.42
        for _ in range(7):
            angle = random.uniform(-2.8, -0.34)
            speed = random.uniform(18.0, 52.0)
            self._particles.append(
                {
                    "x": self._size / 2 + random.uniform(-radius * 0.5, radius * 0.5),
                    "y": self._size * 0.55 + random.uniform(-radius * 0.2, radius * 0.3),
                    "vx": math.cos(angle) * speed,
                    "vy": math.sin(angle) * speed - random.uniform(5.0, 16.0),
                    "life": 0.0,
                    "max": random.uniform(0.6, 1.15),
                    "kind": random.choice(("heart", "heart", "paw", "star")),
                    "size": random.uniform(2.0, 3.6),
                }
            )
        self._last_tick = now
        self._timer.start()
        self.clicked.emit(self._phrase)
        self._show_bubble()
        self.update()

    def _tick(self) -> None:
        now = time.monotonic()
        dt = min(0.05, max(0.001, now - self._last_tick))
        self._last_tick = now
        alive: list[dict[str, float | str]] = []
        for particle in self._particles:
            particle["life"] = float(particle["life"]) + dt
            if float(particle["life"]) >= float(particle["max"]):
                continue
            particle["vy"] = float(particle["vy"]) + 70.0 * dt
            particle["x"] = float(particle["x"]) + float(particle["vx"]) * dt
            particle["y"] = float(particle["y"]) + float(particle["vy"]) * dt
            alive.append(particle)
        self._particles = alive
        if not alive and now - self._click_at > 1.4:
            self._timer.stop()
        self.update()

    def _show_bubble(self) -> None:
        if not self._phrase or not self.isVisible():
            return
        window = self.window()
        if self._bubble is None:
            self._bubble = QLabel(window)
            self._bubble.setObjectName("ChibiBubble")
            self._bubble.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            self._bubble.setStyleSheet(
                "background: #FFF6F8; color: #7C1B31;"
                " border: 1px solid #E23A5E; border-radius: 10px;"
                " padding: 6px 10px; font-weight: 700;"
            )
        self._bubble.setText(self._phrase)
        self._bubble.adjustSize()
        origin = self.mapTo(window, self.rect().topLeft())
        width = self._bubble.width()
        height = self._bubble.height()
        x = origin.x() + (self.width() - width) // 2
        y = origin.y() - height - 8
        if y < 4:
            y = origin.y() + self.height() + 6
        x = max(4, min(x, max(4, window.width() - width - 4)))
        self._bubble.move(x, y)
        self._bubble.raise_()
        self._bubble.show()
        self._bubble_timer.start(2400)

    def _hide_bubble(self) -> None:
        if self._bubble is not None:
            self._bubble.hide()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        w, h = self.width(), self.height()
        cx, cy = w / 2.0, h / 2.0 + 1.0
        radius = min(w, h) * 0.43
        age = time.monotonic() - self._click_at
        lift = 0.0
        angle = 0.0
        scale = 1.0
        if 0.0 <= age <= 1.0:
            decay = math.exp(-age * 4.2)
            angle = 5.0 * math.sin(age * 22.0) * decay
            scale = 1.0 + 0.06 * math.sin(min(age, 0.35) * math.pi / 0.35) * math.exp(
                -age * 2.5
            )
            lift = -4.0 * math.sin(min(1.0, age / 0.3) * math.pi)
        if self._hover:
            scale *= 1.04

        glow = QRadialGradient(cx, cy, radius * 1.75)
        glow.setColorAt(0, QColor(226, 58, 94, 120 if self._hover else 70))
        glow.setColorAt(1, QColor(226, 58, 94, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(glow)
        p.drawEllipse(QPointF(cx, cy), radius * 1.75, radius * 1.75)

        p.setBrush(QColor(0, 0, 0, 65))
        p.drawEllipse(
            QPointF(cx, cy + radius * 0.9),
            radius * 0.72,
            radius * 0.18,
        )

        p.save()
        p.translate(cx, cy + lift)
        p.rotate(angle)
        p.scale(scale, scale)
        disc = QRectF(-radius, -radius, radius * 2, radius * 2)
        p.setBrush(QColor("#FFF6F8"))
        p.drawEllipse(disc)
        inner = disc.adjusted(2.5, 2.5, -2.5, -2.5)
        clip = QPainterPath()
        clip.addEllipse(inner)
        p.save()
        p.setClipPath(clip)
        if self._pixmap.isNull():
            p.fillRect(inner, QColor("#3D1226"))
        else:
            p.drawPixmap(inner.toRect(), self._pixmap)
        p.restore()
        p.setBrush(Qt.NoBrush)
        p.setPen(
            QPen(
                QColor(226, 58, 94, 230 if self._hover else 175),
                1.8 if self._hover else 1.5,
            )
        )
        p.drawEllipse(disc)
        hx, hy = radius * 0.72, radius * 0.64
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#E23A5E"))
        p.drawEllipse(QPointF(hx - 3.4, hy), 4.0, 4.0)
        p.drawEllipse(QPointF(hx + 3.4, hy), 4.0, 4.0)
        p.drawPolygon(
            QPolygonF(
                [
                    QPointF(hx - 7.0, hy + 1.6),
                    QPointF(hx, hy + 8.6),
                    QPointF(hx + 7.0, hy + 1.6),
                    QPointF(hx, hy + 3.2),
                ]
            )
        )
        p.restore()

        if self._hold > 0.0:
            ring_radius = radius * 1.16
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(226, 58, 94, 70), 4.0))
            p.drawEllipse(QPointF(cx, cy), ring_radius, ring_radius)
            p.setPen(QPen(QColor(226, 58, 94, 235), 3.0))
            p.drawArc(
                QRectF(
                    cx - ring_radius,
                    cy - ring_radius,
                    ring_radius * 2,
                    ring_radius * 2,
                ),
                90 * 16,
                int(-360 * 16 * self._hold),
            )

        for particle in self._particles:
            life = float(particle["life"])
            span = float(particle["max"])
            alpha = int(220 * max(0.0, 1.0 - life / span))
            size = float(particle["size"])
            color = QColor(255, 150, 180, alpha)
            kind = str(particle["kind"])
            if kind == "heart":
                HeroArt._heart(
                    p,
                    QPointF(float(particle["x"]), float(particle["y"])),
                    size,
                    color,
                )
            elif kind == "paw":
                HeroArt._paw(
                    p,
                    QPointF(float(particle["x"]), float(particle["y"])),
                    size * 0.8,
                    color,
                )
            else:
                p.setPen(Qt.NoPen)
                p.setBrush(color)
                p.drawEllipse(
                    QPointF(float(particle["x"]), float(particle["y"])),
                    size * 0.4,
                    size * 0.4,
                )
        p.end()


class HeroArt(QWidget):
    """首页横幅右侧的 Q 版 OC 头像贴纸，可以戳一戳。"""

    clicked = Signal(str)
    PHRASES = (
        "喵？",
        "别戳了啦",
        "摸头要收费",
        "抓到你啦",
        "哼，变态",
        "猫爪盖章",
        "再戳就咬你",
        "想我了吗",
        "今天也要一起玩",
        "本喵在看着你哦",
        "不许偷偷装整合包",
        "耳朵不可以揪",
    )
    DEVELOPER_PHRASES = (
        "开发者大人，今天也要修 bug 吗",
        "猫猫收到新的投诉啦",
        "收件箱在闪，要打开看看吗",
        "先深呼吸，再看堆栈",
        "反馈已归档，猫爪盖章",
        "这次发布稳了吗？",
        "别熬太晚，猫猫会心疼的",
        "开发者模式已确认，只有你能看",
        "要猫猫帮你复现一下吗",
        "代码会骗人，日志不会",
        "改完记得跑回归测试",
        "这版修完就发布吧",
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumWidth(300)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("左键戳一戳 · 右键对话 · 右键长按菜单")
        self._pixmap = icons.chibi_pixmap(640)
        self._press = False
        self._hover = False
        self._hold = 0.0
        self._hold_started = 0.0
        self._hold_active = False
        self._hold_fired = False
        self._hold_timer = QTimer(self)
        self._hold_timer.setInterval(16)
        self._hold_timer.timeout.connect(self._hold_tick)
        self._click_at = -10.0
        self._phrase = ""
        self._particles: list[dict[str, float | str]] = []
        self._last_tick = time.monotonic()
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    def _body_rect(self) -> QRectF:
        w, h = self.width(), self.height()
        if self._pixmap.isNull():
            return QRectF(w * 0.55, h * 0.1, 130, 130)
        side = max(120.0, h * 0.9)
        return QRectF(w * 0.63 - side / 2.0, (h - side) / 2.0, side, side)

    def _hit(self, pos: QPointF) -> bool:
        body = self._body_rect()
        dx = pos.x() - body.center().x()
        dy = pos.y() - body.center().y()
        radius = body.width() * 0.52
        return dx * dx + dy * dy <= radius * radius

    def enterEvent(self, event) -> None:
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hover = False
        self._cancel_hold()
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self._hit(
            event.position()
        ):
            self._press = True
            event.accept()
            return
        if event.button() == Qt.RightButton and self._hit(event.position()):
            self._begin_hold()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self._press:
            self._press = False
            if self._hit(event.position()):
                self._poke()
                event.accept()
                return
        if event.button() == Qt.RightButton:
            was_active = self._hold_active
            fired = self._hold_fired
            self._cancel_hold()
            if was_active and not fired:
                _open_oc_chat(self)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event) -> None:
        event.accept()

    def _begin_hold(self) -> None:
        self._hold_active = True
        self._hold_fired = False
        self._hold_started = time.monotonic()
        self._hold = 0.0
        self._hold_timer.start()
        self.update()

    def _cancel_hold(self) -> None:
        if not self._hold_active and self._hold <= 0.0:
            return
        self._hold_active = False
        self._hold_fired = False
        self._hold = 0.0
        self._hold_timer.stop()
        self.update()

    def _hold_tick(self) -> None:
        if not self._hold_active:
            self._hold_timer.stop()
            return
        elapsed = time.monotonic() - self._hold_started
        self._hold = min(1.0, elapsed / OC_MENU_HOLD_SECONDS)
        self.update()
        if self._hold >= 1.0 and not self._hold_fired:
            self._hold_fired = True
            self._hold_active = False
            self._hold_timer.stop()
            self._hold = 0.0
            self.update()
            _open_oc_menu(self)

    def _poke(self) -> None:
        now = time.monotonic()
        self._click_at = now
        self._phrase = random.choice(
            self.DEVELOPER_PHRASES if developer_mode() else self.PHRASES
        )
        body = self._body_rect()
        for _ in range(10):
            angle = random.uniform(-2.75, -0.39)
            speed = random.uniform(26.0, 86.0)
            self._particles.append(
                {
                    "x": body.center().x()
                    + random.uniform(-body.width() * 0.42, body.width() * 0.42),
                    "y": body.center().y()
                    + random.uniform(-body.height() * 0.2, body.height() * 0.32),
                    "vx": math.cos(angle) * speed,
                    "vy": math.sin(angle) * speed - random.uniform(8.0, 26.0),
                    "life": 0.0,
                    "max": random.uniform(0.7, 1.35),
                    "kind": random.choice(("heart", "heart", "paw", "star")),
                    "size": random.uniform(3.0, 5.4),
                }
            )
        self._last_tick = now
        self._timer.start()
        self.clicked.emit(self._phrase)
        self.update()

    def _tick(self) -> None:
        now = time.monotonic()
        dt = min(0.05, max(0.001, now - self._last_tick))
        self._last_tick = now
        alive: list[dict[str, float | str]] = []
        for particle in self._particles:
            particle["life"] = float(particle["life"]) + dt
            if float(particle["life"]) >= float(particle["max"]):
                continue
            particle["vy"] = float(particle["vy"]) + 120.0 * dt
            particle["x"] = float(particle["x"]) + float(particle["vx"]) * dt
            particle["y"] = float(particle["y"]) + float(particle["vy"]) * dt
            alive.append(particle)
        self._particles = alive
        if not alive and now - self._click_at > 2.7:
            self._phrase = ""
            self._timer.stop()
        self.update()

    @staticmethod
    def _bubble_font() -> QFont:
        # 用像素字号而不是磅值，避免不同 DPI 下字被放大后挤出气泡。
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(16)
        font.setBold(True)
        return font

    @staticmethod
    def _bubble_text_lines(
        font: QFont, text: str, width: float
    ) -> tuple[QTextLayout, list, float, float]:
        """按给定宽度排版台词，返回逐行对象、总行高和最宽行。"""
        layout = QTextLayout(text, font)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        layout.beginLayout()
        lines: list = []
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(max(1.0, float(width)))
            lines.append(line)
        layout.endLayout()
        total_h = sum(float(line.height()) for line in lines)
        max_w = max((float(line.naturalTextWidth()) for line in lines), default=0.0)
        return layout, lines, total_h, max_w

    def _bubble_layout(self, lift: float = 0.0) -> tuple[QRectF, QRectF, QFont]:
        """按台词长度计算气泡与文字区域，长台词自动换行，避免被裁切。"""
        font = self._bubble_font()
        metrics = QFontMetrics(font)
        body = self._body_rect()
        pad_x, pad_y = 9.0, 9.0
        available_w = max(108.0, body.left() - 18.0)
        max_text_w = max(76.0, available_w - pad_x * 2)
        natural_w = float(metrics.horizontalAdvance(self._phrase))
        text_w = max(64.0, min(natural_w, max_text_w))
        _layout, _lines, needed_h, needed_w = self._bubble_text_lines(
            font, self._phrase, text_w
        )
        bubble_w = max(
            104.0,
            min(available_w, max(needed_w, text_w) + pad_x * 2 + 2.0),
        )
        # 气泡最终宽度可能比试排宽度略宽，按最终宽度重新排版一次。
        final_text_w = max(1.0, bubble_w - pad_x * 2)
        _layout, _lines, needed_h, _needed_w = self._bubble_text_lines(
            font, self._phrase, final_text_w
        )
        bubble_h = max(40.0, needed_h + pad_y * 2 + 2.0)
        bx = max(6.0, body.left() - bubble_w - 12.0)
        by = body.center().y() - bubble_h / 2.0 + lift * 0.6
        by = max(4.0, min(by, max(4.0, self.height() - bubble_h - 4.0)))
        bubble = QRectF(bx, by, bubble_w, bubble_h)
        text_rect = bubble.adjusted(pad_x, pad_y, -pad_x, -pad_y)
        return bubble, text_rect, font

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        w, h = self.width(), self.height()
        body = self._body_rect()
        cx, cy = body.center().x(), body.center().y()

        glow = QRadialGradient(cx, cy, max(80.0, h * 0.72))
        glow.setColorAt(0, QColor(226, 58, 94, 95))
        glow.setColorAt(0.55, QColor(120, 30, 60, 45))
        glow.setColorAt(1, QColor(30, 8, 20, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(glow)
        p.drawEllipse(QPointF(cx, cy), h * 0.72, h * 0.72)

        # 装饰圆环
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 210, 225, 26), 1))
        ring = max(body.width(), body.height()) * 0.64
        p.drawEllipse(QPointF(cx, cy), ring, ring)
        p.drawEllipse(QPointF(cx, cy), ring * 1.2, ring * 1.2)

        # 星点与小爪印
        stars = [
            (0.40, 0.24, 2.0), (0.92, 0.20, 1.6), (0.86, 0.80, 1.8),
            (0.44, 0.82, 1.4), (0.52, 0.12, 1.1), (0.97, 0.55, 1.4),
        ]
        p.setPen(Qt.NoPen)
        for sx, sy, r in stars:
            p.setBrush(QColor(255, 225, 235, 130))
            p.drawEllipse(QPointF(w * sx, h * sy), r, r)

        for px, py, s in ((0.34, 0.62, 5.0), (0.94, 0.34, 4.0), (0.80, 0.90, 3.6)):
            self._paw(p, QPointF(w * px, h * py), s, QColor(255, 190, 208, 55))

        # 点击后的弹跳与歪头
        age = time.monotonic() - self._click_at
        lift = 0.0
        angle = 0.0
        scale = 1.0
        if 0.0 <= age <= 1.4:
            decay = math.exp(-age * 3.1)
            angle = 4.2 * math.sin(age * 18.0) * decay
            scale = 1.0 + 0.055 * math.sin(
                min(age, 0.55) * math.pi / 0.55
            ) * math.exp(-age * 2.0)
            lift = -8.0 * math.sin(min(1.0, age / 0.45) * math.pi)
        if self._hover:
            scale *= 1.02
            angle += 1.1

        # 贴纸投影
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 80))
        p.drawEllipse(
            QPointF(body.center().x(), body.bottom() + 2),
            body.width() * 0.4,
            max(6.0, h * 0.028),
        )

        radius = body.width() / 2.0
        p.save()
        p.translate(body.center().x(), body.center().y() + lift)
        p.rotate(angle)
        p.scale(scale, scale)

        disc = QRectF(-radius, -radius, radius * 2, radius * 2)
        p.setBrush(QColor("#FFF6F8"))
        p.drawEllipse(disc)
        inner = disc.adjusted(4, 4, -4, -4)
        clip = QPainterPath()
        clip.addEllipse(inner)
        p.save()
        p.setClipPath(clip)
        if self._pixmap.isNull():
            p.fillRect(inner, QColor("#3D1226"))
        else:
            p.drawPixmap(inner.toRect(), self._pixmap)
        p.restore()

        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(226, 58, 94, 210), 2.2))
        p.drawEllipse(disc)

        # 右下角小爱心
        hx, hy = radius * 0.74, radius * 0.64
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#E23A5E"))
        p.drawEllipse(QPointF(hx - 5, hy), 6.0, 6.0)
        p.drawEllipse(QPointF(hx + 5, hy), 6.0, 6.0)
        p.drawPolygon(
            QPolygonF(
                [
                    QPointF(hx - 11, hy + 2),
                    QPointF(hx, hy + 14),
                    QPointF(hx + 11, hy + 2),
                    QPointF(hx, hy + 4),
                ]
            )
        )
        p.restore()

        if self._hold > 0.0:
            ring_radius = radius * 1.18
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(226, 58, 94, 75), 5.0))
            p.drawEllipse(QPointF(cx, cy), ring_radius, ring_radius)
            p.setPen(QPen(QColor(226, 58, 94, 235), 3.4))
            p.drawArc(
                QRectF(
                    cx - ring_radius,
                    cy - ring_radius,
                    ring_radius * 2,
                    ring_radius * 2,
                ),
                90 * 16,
                int(-360 * 16 * self._hold),
            )

        # 粒子
        for particle in self._particles:
            life = float(particle["life"])
            span = float(particle["max"])
            alpha = int(220 * max(0.0, 1.0 - life / span))
            size = float(particle["size"])
            color = QColor(255, 170, 195, alpha)
            kind = str(particle["kind"])
            if kind == "heart":
                self._heart(
                    p, QPointF(float(particle["x"]), float(particle["y"])),
                    size, color,
                )
            elif kind == "paw":
                self._paw(
                    p, QPointF(float(particle["x"]), float(particle["y"])),
                    size * 0.85, color,
                )
            else:
                p.setPen(Qt.NoPen)
                p.setBrush(color)
                p.drawEllipse(
                    QPointF(float(particle["x"]), float(particle["y"])),
                    size * 0.45, size * 0.45,
                )

        # 气泡台词
        if self._phrase and age <= 2.6:
            alpha = 255
            if age > 2.0:
                alpha = int(255 * max(0.0, (2.6 - age) / 0.6))
            bubble, text_rect, font = self._bubble_layout(lift)
            bubble_h = bubble.height()
            by = bubble.top()
            p.setOpacity(alpha / 255.0)
            p.setPen(QPen(QColor(226, 58, 94, 150), 1.4))
            p.setBrush(QColor(255, 246, 248, 245))
            p.drawRoundedRect(bubble, 11, 11)
            tail = QPolygonF(
                [
                    QPointF(bubble.right() - 2, by + bubble_h * 0.38),
                    QPointF(bubble.right() + 11, by + bubble_h * 0.5),
                    QPointF(bubble.right() - 2, by + bubble_h * 0.62),
                ]
            )
            p.setBrush(QColor(255, 246, 248, 245))
            p.drawPolygon(tail)
            p.setPen(QPen(QColor("#7C1B31")))
            p.setFont(font)
            # 逐行按基线绘制，行高取自 QTextLayout，避免 drawText 的
            # 矩形裁切在部分 DPI 下切掉中文的上下沿。
            _layout, lines, total_h, _max_w = self._bubble_text_lines(
                font, self._phrase, text_rect.width()
            )
            y = text_rect.top() + max(
                0.0, (text_rect.height() - total_h) / 2.0
            )
            for line in lines:
                x = text_rect.left() + max(
                    0.0, (text_rect.width() - line.naturalTextWidth()) / 2.0
                )
                line.draw(p, QPointF(x, y))
                y += line.height()
            p.setOpacity(1.0)

        p.end()

    @staticmethod
    def _heart(p: QPainter, center: QPointF, size: float, color: QColor) -> None:
        path = QPainterPath()
        x, y = center.x(), center.y()
        path.moveTo(x, y + size * 0.8)
        path.cubicTo(
            x - size * 1.5, y - size * 0.3,
            x - size * 0.9, y - size * 1.2,
            x, y - size * 0.45,
        )
        path.cubicTo(
            x + size * 0.9, y - size * 1.2,
            x + size * 1.5, y - size * 0.3,
            x, y + size * 0.8,
        )
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawPath(path)

    @staticmethod
    def _paw(p: QPainter, center: QPointF, size: float, color: QColor) -> None:
        p.setPen(Qt.NoPen)
        p.setBrush(color)
        p.drawEllipse(center, size * 1.25, size)
        for dx, dy in ((-1.3, -1.5), (-0.45, -2.0), (0.45, -2.0), (1.3, -1.5)):
            p.drawEllipse(
                QPointF(center.x() + dx * size, center.y() + dy * size),
                size * 0.45,
                size * 0.55,
            )


class VersionRow(QFrame):
    clicked = Signal(str)
    double_clicked = Signal(str)
    delete_requested = Signal(str)
    export_requested = Signal(str)
    migrate_requested = Signal(str)
    settings_requested = Signal(str)
    worlds_requested = Signal(str)

    def __init__(
        self,
        summary: VersionSummary,
        selected: bool = False,
        parent: QWidget | None = None,
        bound_loader: str = "",
        save_count: int = 0,
        server_count: int = 0,
        display_name: str = "",
    ) -> None:
        super().__init__(parent)
        self.summary = summary
        self.bound_loader = bound_loader
        self.setObjectName("SelectRow")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(60)
        self.setProperty("selected", "true" if selected else "false")

        accent = LOADER_COLORS.get(
            bound_loader or summary.loader, colors()["accent"]
        )
        if summary.error:
            accent = colors()["red"]

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(11)

        mark = QLabel()
        mark.setFixedSize(34, 34)
        mark.setAlignment(Qt.AlignCenter)
        mark.setPixmap(icons.pixmap("cube", accent, 22))

        info = QVBoxLayout()
        info.setSpacing(2)
        title = QHBoxLayout()
        title.setSpacing(6)
        name = QLabel(display_name or summary.id)
        name.setStyleSheet("font-weight: 700; font-size: 13px;")
        if display_name and display_name != summary.id:
            name.setToolTip(f"内部版本：{summary.id}")
        title.addWidget(name)
        loader_name = bound_loader or summary.loader
        kind = loader_name or summary.type_name
        badge_kind = "purple" if loader_name else ("green" if summary.type == "release" else "orange")
        title.addWidget(badge(kind, badge_kind))
        if bound_loader:
            title.addWidget(badge("已绑定", "blue"))
        if summary.error:
            title.addWidget(badge("损坏", "red"))
        title.addStretch(1)
        info.addLayout(title)

        meta_parts = []
        if bound_loader:
            meta_parts.append(f"加载器 {bound_loader}")
        if summary.release_time:
            meta_parts.append(summary.release_time[:10])
        if summary.java_major:
            meta_parts.append(f"Java {summary.java_major}+")
        meta_parts.append(f"{save_count} 个存档 · {server_count} 个服务器")
        if summary.error:
            meta_parts.append(summary.error)
        meta = QLabel(" · ".join(meta_parts) or "本地版本")
        meta.setObjectName("Tiny")
        meta.setToolTip(meta.text())
        meta.setMinimumWidth(0)
        meta.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        info.addWidget(meta)

        layout.addWidget(mark)
        layout.addLayout(info, 1)

        check = QLabel()
        if selected:
            check.setPixmap(icons.pixmap("check", colors()["accent"], 18))
        check.setFixedWidth(20)
        layout.addWidget(check)

        worlds_btn = icon_button(
            "globe",
            f"存档与服务器：{save_count} 个单人存档，{server_count} 个多人服务器",
            colors()["muted"],
            28,
            15,
        )
        worlds_btn.clicked.connect(
            lambda _=False: self.worlds_requested.emit(self.summary.id)
        )
        layout.addWidget(worlds_btn)

        settings_btn = icon_button(
            "settings", "版本设置：选择原版或已安装的加载器", colors()["muted"], 28, 15
        )
        settings_btn.clicked.connect(
            lambda _=False: self.settings_requested.emit(self.summary.id)
        )
        layout.addWidget(settings_btn)

        export_btn = icon_button("package", "打包此版本（含 mods / 配置）", colors()["muted"], 28, 15)
        export_btn.clicked.connect(
            lambda _=False: self.export_requested.emit(self.summary.id)
        )
        layout.addWidget(export_btn)

        migrate_btn = icon_button("migrate", "迁移此版本的存档 / Mod", colors()["muted"], 28, 15)
        migrate_btn.clicked.connect(
            lambda _=False: self.migrate_requested.emit(self.summary.id)
        )
        layout.addWidget(migrate_btn)

        delete_btn = icon_button("trash", "删除此版本", colors()["muted"], 28, 15)
        delete_btn.clicked.connect(
            lambda _=False: self.delete_requested.emit(self.summary.id)
        )
        layout.addWidget(delete_btn)

        transparent_children(self)
        worlds_btn.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        settings_btn.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        export_btn.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        migrate_btn.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        delete_btn.setAttribute(Qt.WA_TransparentForMouseEvents, False)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.summary.id)
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.double_clicked.emit(self.summary.id)
        super().mouseDoubleClickEvent(event)


class LogPanel(QFrame):
    closed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("LogPanel")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setMaximumHeight(0)
        self.setVisible(False)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 8, 18, 12)
        layout.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(8)
        dot = QLabel("●")
        dot.setStyleSheet(f"color: {colors()['green']}; font-size: 9px;")
        header.addWidget(dot)
        title = QLabel("运行日志")
        title.setStyleSheet("font-weight: 700;")
        header.addWidget(title)
        tip = QLabel("游戏输出与启动过程会显示在这里")
        tip.setObjectName("Tiny")
        header.addWidget(tip)
        header.addStretch(1)

        copy_btn = icon_button("copy", "复制日志", size=28, icon_size=15)
        clear_btn = icon_button("trash", "清空日志", size=28, icon_size=15)
        close_btn = icon_button("close", "收起", size=28, icon_size=15)
        copy_btn.clicked.connect(self.copy_all)
        clear_btn.clicked.connect(self.clear)
        close_btn.clicked.connect(self.close_panel)
        header.addWidget(copy_btn)
        header.addWidget(clear_btn)
        header.addWidget(close_btn)

        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setMaximumBlockCount(3000)
        self.text.setMinimumHeight(100)
        self.text.setPlaceholderText("暂无日志")

        layout.addLayout(header)
        layout.addWidget(self.text, 1)

        self._animation = QPropertyAnimation(self, b"maximumHeight", self)
        self._animation.setDuration(180)
        self._animation.setEasingCurve(QEasingCurve.OutCubic)

    def append(self, line: str) -> None:
        from datetime import datetime

        stamp = datetime.now().strftime("%H:%M:%S")
        self.text.appendPlainText(f"[{stamp}] {line}")
        bar = self.text.verticalScrollBar()
        bar.setValue(bar.maximum())

    def clear(self) -> None:
        self.text.clear()

    def copy_all(self) -> None:
        QApplication.clipboard().setText(self.text.toPlainText())

    def open_panel(self) -> None:
        if self.isVisible() and self.maximumHeight() > 0:
            return
        self.setVisible(True)
        self._animation.stop()
        self._animation.setStartValue(self.maximumHeight())
        self._animation.setEndValue(230)
        self._animation.start()

    def close_panel(self) -> None:
        if not self.isVisible():
            return
        self._animation.stop()
        self._animation.setStartValue(self.maximumHeight())
        self._animation.setEndValue(0)
        try:
            self._animation.finished.disconnect(self._hide_after)
        except (RuntimeError, TypeError):
            pass
        self._animation.finished.connect(self._hide_after)
        self._animation.start()

    def _hide_after(self) -> None:
        if self.maximumHeight() <= 1:
            self.setVisible(False)
        self.closed.emit()


class Toast(QFrame):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("Toast")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setLayout(QHBoxLayout())
        self.layout().setContentsMargins(14, 9, 14, 9)
        self.layout().setSpacing(8)
        self._icon = QLabel()
        self._label = QLabel()
        self._label.setWordWrap(False)
        self._label.setStyleSheet("color: white; font-weight: 600;")
        self.layout().addWidget(self._icon)
        self.layout().addWidget(self._label)

        self._effect = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self._effect)
        self._anim = QPropertyAnimation(self._effect, b"opacity", self)
        self._anim.setDuration(180)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._fade_out)
        self.hide()

    def show_message(self, text: str, kind: str = "info") -> None:
        c = colors()
        if kind == "error":
            color = c["red"]
        elif kind == "success":
            color = c["green"]
        else:
            color = c["accent"]
        self._icon.setPixmap(
            icons.pixmap("check" if kind == "success" else ("warning" if kind == "error" else "bolt"), color, 15)
        )
        self._label.setText(text)
        self._label.adjustSize()
        self.adjustSize()
        parent = self.parentWidget()
        if parent:
            width = min(self.width(), parent.width() - 48)
            self.setFixedWidth(max(180, width + 48))
            self.adjustSize()
            x = (parent.width() - self.width()) // 2
            y = parent.height() - self.height() - 58
            self.move(max(16, x), max(16, y))
        self.raise_()
        self.show()
        self._effect.setOpacity(0.0)
        self._anim.stop()
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.start()
        self._timer.start(2600)

    def _fade_out(self) -> None:
        self._anim.stop()
        self._anim.setStartValue(self._effect.opacity())
        self._anim.setEndValue(0.0)
        self._anim.finished.connect(self._hide_once)
        self._anim.start()

    def _hide_once(self) -> None:
        try:
            self._anim.finished.disconnect(self._hide_once)
        except (RuntimeError, TypeError):
            pass
        self.hide()


class DependencyBar(QWidget):
    """必需前置 Mod 的导航条：显示可点击的前置项目与返回按钮。"""

    dependency_clicked = Signal(str, str)
    missing_clicked = Signal(object)
    back_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(4)
        self._deps: list[dict] = []
        self._projects: dict[str, dict] = {}
        self._statuses: dict[str, str] = {}
        self._show_back = False
        self._loading = False
        self.setVisible(False)

    @staticmethod
    def dependency_name(dep: dict, projects: dict[str, dict]) -> str:
        project_id = str(dep.get("project_id") or "")
        project = projects.get(project_id) or {}
        title = str(project.get("title") or project.get("slug") or "").strip()
        if title:
            return title
        filename = str(dep.get("file_name") or "").rsplit("/", 1)[-1]
        if filename.lower().endswith(".jar"):
            filename = filename[:-4]
        return filename or project_id or "未知前置"

    def set_state(
        self,
        deps: list[dict] | None = None,
        *,
        show_back: bool = False,
        projects: dict[str, dict] | None = None,
        loading: bool = False,
        statuses: dict[str, str] | None = None,
    ) -> None:
        self._deps = [
            dep
            for dep in deps or []
            if isinstance(dep, dict) and str(dep.get("project_id") or "")
        ]
        self._show_back = bool(show_back)
        self._loading = bool(loading)
        if projects:
            self._projects.update(projects)
        if statuses is not None:
            self._statuses = {
                str(key): str(value)
                for key, value in statuses.items()
                if str(key)
            }
        elif not self._deps:
            self._statuses = {}
        self._rebuild()

    def update_projects(self, projects: dict[str, dict]) -> None:
        if not projects:
            return
        self._projects.update(projects)
        if self._deps:
            self._rebuild()

    def clear(self) -> None:
        self._deps = []
        self._loading = False
        self._show_back = False
        self._statuses = {}
        self.setVisible(False)
        self._clear_widgets()

    def _clear_widgets(self) -> None:
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.setParent(None)
                widget.deleteLater()

    def _rebuild(self) -> None:
        self._clear_widgets()
        if self._show_back:
            back = QPushButton("返回")
            back.setObjectName("Ghost")
            back.setCursor(Qt.PointingHandCursor)
            back.setIcon(icons.icon("chevron-left", colors()["text2"], 12))
            back.setStyleSheet("font-size: 11px; padding: 3px 8px;")
            back.setToolTip("返回上一个 Mod")
            back.clicked.connect(self.back_clicked.emit)
            self._layout.addWidget(back)

        if self._deps:
            status_labels = {
                "installed": "已安装",
                "disabled": "已禁用",
                "missing": "缺失",
            }
            status_colors = {
                "installed": colors()["green"],
                "disabled": colors()["orange"],
                "missing": colors()["red"],
            }
            missing: list[dict] = []
            for dep in self._deps:
                project_id = str(dep.get("project_id") or "")
                version_id = str(dep.get("version_id") or "")
                status = self._statuses.get(project_id, "")
                if status == "missing":
                    missing.append(dep)
                name = self.dependency_name(dep, self._projects)
                label = name if len(name) <= 22 else name[:21] + "…"
                suffix = (
                    f" · {status_labels[status]}" if status in status_labels else ""
                )
                button = QPushButton(f"前置：{label}{suffix}")
                button.setObjectName("Ghost")
                button.setCursor(Qt.PointingHandCursor)
                icon_color = status_colors.get(status, colors()["text2"])
                button.setIcon(icons.icon("download", icon_color, 12))
                button.setStyleSheet(
                    f"font-size: 11px; padding: 3px 8px; color: {icon_color};"
                )
                tip = f"点击查看并下载前置 Mod：{name}"
                if status == "installed":
                    tip = f"已安装：{name}\n点击查看详情或切换版本"
                elif status == "disabled":
                    tip = f"已安装但被禁用：{name}\n请在 Mod 管理里启用"
                elif status == "missing":
                    tip = f"尚未安装：{name}\n点击查看并下载"
                if dep.get("file_name"):
                    tip += f"\n当前文件要求：{dep.get('file_name')}"
                button.setToolTip(tip)
                button.clicked.connect(
                    lambda _=False, pid=project_id, vid=version_id: self.dependency_clicked.emit(pid, vid)
                )
                self._layout.addWidget(button)
            if missing:
                fill = QPushButton(f"补全缺失（{len(missing)}）")
                fill.setObjectName("Primary")
                fill.setCursor(Qt.PointingHandCursor)
                fill.setIcon(icons.icon("download", "#FFFFFF", 12))
                fill.setStyleSheet("font-size: 11px; padding: 3px 10px;")
                fill.setToolTip("一次性下载所有尚未安装的必需前置 Mod")
                fill.clicked.connect(
                    lambda _=False, items=list(missing): self.missing_clicked.emit(items)
                )
                self._layout.addWidget(fill)
        elif self._loading:
            hint = QLabel("正在读取前置 Mod…")
            hint.setObjectName("Tiny")
            self._layout.addWidget(hint)

        self._layout.addStretch(1)
        self.setVisible(self._show_back or bool(self._deps) or self._loading)


def main_window_of(widget):
    """从页面 / 对话框往上找主窗口，供需要 config/toast 的子对话框使用。"""
    node = widget
    for _ in range(6):
        if node is None:
            return None
        if hasattr(node, "config") and hasattr(node, "toast"):
            return node
        node = node.parent()
    return None
