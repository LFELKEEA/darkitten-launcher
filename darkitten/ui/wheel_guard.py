"""禁止用滚轮改控件值。

组合框、滑杆、数字框、标签栏在鼠标滚轮经过时会被 Qt 直接改值，
用户在滚动页面时很容易误操作。这里在应用层拦截这些控件的滚轮
事件，并把滚动转发给最近的滚动区域视口，页面照常滚动，控件值
保持不变。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPointF
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDial,
    QSlider,
    QTabBar,
    QWidget,
)

# QScrollBar 不在此列：滚动条的滚轮本来就是滚动页面。
_BLOCKED_TYPES = (QComboBox, QSlider, QDial, QAbstractSpinBox, QTabBar)

_guard: "WheelGuard | None" = None


class WheelGuard(QObject):
    """应用级事件过滤器：拦下控件的滚轮改值，改为滚动所在页面。"""

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt 命名
        if event.type() != QEvent.Wheel or not isinstance(obj, _BLOCKED_TYPES):
            return False
        if not isinstance(obj, QWidget):
            return False
        event.ignore()
        area = obj.parentWidget()
        while area is not None and not isinstance(area, QAbstractScrollArea):
            area = area.parentWidget()
        if area is not None:
            viewport = area.viewport()
            if viewport is not None:
                position = viewport.mapFromGlobal(
                    event.globalPosition().toPoint()
                )
                clone = QWheelEvent(
                    QPointF(position),
                    event.globalPosition(),
                    event.pixelDelta(),
                    event.angleDelta(),
                    event.buttons(),
                    event.modifiers(),
                    event.phase(),
                    event.inverted(),
                )
                QApplication.sendEvent(viewport, clone)
        return True


def install_wheel_guard(app: QApplication | None = None) -> WheelGuard | None:
    """给 QApplication 装一次全局滚轮防护，重复调用不会重复安装。"""

    global _guard
    target = app or QApplication.instance()
    if not isinstance(target, QApplication):
        return None
    if _guard is not None and _guard.parent() is target:
        return _guard
    if _guard is not None:
        target.removeEventFilter(_guard)
    guard = WheelGuard(target)
    target.installEventFilter(guard)
    _guard = guard
    return guard
