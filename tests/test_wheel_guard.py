"""全局滚轮防护：滚轮只滚页面，不改控件值。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QWheelEvent  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QComboBox,
    QScrollArea,
    QSlider,
    QSpinBox,
    QTabBar,
    QVBoxLayout,
    QWidget,
)

from darkitten.ui.wheel_guard import WheelGuard, install_wheel_guard  # noqa: E402

APP = QApplication.instance() or QApplication([])
GUARD = install_wheel_guard(APP)


def _wheel_on(widget: QWidget, delta: int = -120) -> None:
    pos = widget.rect().center()
    global_pos = widget.mapToGlobal(pos)
    event = QWheelEvent(
        QPointF(pos),
        QPointF(global_pos),
        QPoint(),
        QPoint(0, delta),
        Qt.NoButton,
        Qt.NoModifier,
        Qt.NoScrollPhase,
        False,
    )
    QApplication.sendEvent(widget, event)


class WheelGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        holder = QWidget()
        holder.setMinimumHeight(900)
        layout = QVBoxLayout(holder)
        self.combo = QComboBox()
        self.combo.addItems(["a", "b", "c"])
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, 100)
        self.slider.setValue(50)
        self.spin = QSpinBox()
        self.spin.setRange(0, 100)
        self.spin.setValue(7)
        self.tabs = QTabBar()
        self.tabs.addTab("one")
        self.tabs.addTab("two")
        for widget in (self.combo, self.slider, self.spin, self.tabs):
            layout.addWidget(widget)
        layout.addStretch(1)
        self.area.setWidget(holder)
        self.area.resize(320, 220)
        self.area.show()
        QApplication.processEvents()

    def tearDown(self) -> None:
        self.area.close()
        self.area.deleteLater()
        QApplication.processEvents()

    def test_guard_installed(self) -> None:
        self.assertIsInstance(GUARD, WheelGuard)
        self.assertIs(install_wheel_guard(APP), GUARD)

    def test_scrollable_content(self) -> None:
        self.assertGreater(self.area.verticalScrollBar().maximum(), 0)

    def test_combo_wheel_does_not_change_value(self) -> None:
        self.combo.setCurrentIndex(0)
        before = self.area.verticalScrollBar().value()
        _wheel_on(self.combo)
        self.assertEqual(self.combo.currentIndex(), 0)
        self.assertGreater(self.area.verticalScrollBar().value(), before)

    def test_slider_wheel_does_not_change_value(self) -> None:
        before = self.area.verticalScrollBar().value()
        _wheel_on(self.slider)
        self.assertEqual(self.slider.value(), 50)
        self.assertGreater(self.area.verticalScrollBar().value(), before)

    def test_spin_wheel_does_not_change_value(self) -> None:
        before = self.area.verticalScrollBar().value()
        _wheel_on(self.spin)
        self.assertEqual(self.spin.value(), 7)
        self.assertGreater(self.area.verticalScrollBar().value(), before)

    def test_tabbar_wheel_does_not_switch_tab(self) -> None:
        self.tabs.setCurrentIndex(0)
        before = self.area.verticalScrollBar().value()
        _wheel_on(self.tabs)
        self.assertEqual(self.tabs.currentIndex(), 0)
        self.assertGreater(self.area.verticalScrollBar().value(), before)

    def test_wheel_on_viewport_still_scrolls(self) -> None:
        before = self.area.verticalScrollBar().value()
        _wheel_on(self.area.viewport())
        self.assertGreater(self.area.verticalScrollBar().value(), before)

    def test_slider_without_scroll_area_is_ignored(self) -> None:
        slider = QSlider(Qt.Horizontal)
        slider.setRange(0, 100)
        slider.setValue(30)
        slider.show()
        _wheel_on(slider)
        self.assertEqual(slider.value(), 30)
        slider.close()
        slider.deleteLater()


if __name__ == "__main__":
    unittest.main()
