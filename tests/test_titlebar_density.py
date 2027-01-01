"""顶栏密度：窗口变窄时逐级收紧，但导航标签必须保持完整宽度。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication

from darkitten.ui.main_window import MainWindow
from darkitten.ui.widgets import NavButton


class _FakeButton:
    def __init__(self) -> None:
        self.level = -1

    def set_density(self, level: int) -> None:
        self.level = int(level)


class _FakeGap:
    def __init__(self) -> None:
        self.size = None

    def changeSize(self, width: int, height: int) -> None:
        self.size = width


class _FakeAccountChip:
    full = 159

    def __init__(self) -> None:
        self.compact = None

    def full_width(self) -> int:
        return self.full

    def set_compact(self, compact: bool) -> None:
        self.compact = bool(compact)


class _FakeDownloadChip:
    def __init__(self) -> None:
        self.compact = None

    def set_compact(self, compact: bool) -> None:
        self.compact = bool(compact)


class _FakeLabel:
    def __init__(self) -> None:
        self.visible = None

    def minimumWidth(self) -> int:
        return 142

    def setVisible(self, visible: bool) -> None:
        self.visible = bool(visible)


class _FakeLayout:
    def __init__(self) -> None:
        self.invalidated = False

    def invalidate(self) -> None:
        self.invalidated = True


class _FakeTitlebar:
    def __init__(self) -> None:
        self._layout = _FakeLayout()

    def layout(self) -> _FakeLayout:
        return self._layout


class _Harness:
    """只实现 _apply_titlebar_mode 依赖的属性，验证档位决策本身。"""

    _apply_titlebar_mode = MainWindow._apply_titlebar_mode
    _nav_need = MainWindow._nav_need

    def __init__(self, width: int) -> None:
        self._width = width
        self.nav_buttons = {f"nav{i}": _FakeButton() for i in range(10)}
        # 与真实字体下的实测值一致：常规 822 / 紧凑 740 / 最紧凑 640 / 贴身 600。
        self._nav_need_cache = (822, 740, 640, 600)
        self.brand_name = _FakeLabel()
        self.brand_tag = _FakeLabel()
        self._brand_gap = _FakeGap()
        self._nav_gaps = [_FakeGap() for _ in range(10)]
        self.account_chip = _FakeAccountChip()
        self.download_chip = _FakeDownloadChip()
        self.titlebar = _FakeTitlebar()

    def width(self) -> int:
        return self._width

    def level(self) -> int:
        return next(iter(self.nav_buttons.values())).level

    def levels(self) -> set[int]:
        return {button.level for button in self.nav_buttons.values()}


class TitlebarModeTests(unittest.TestCase):
    def test_minimum_width_uses_most_compact_nav_and_hides_brand(self) -> None:
        window = _Harness(980)
        window._apply_titlebar_mode()
        self.assertFalse(window.brand_name.visible)
        self.assertFalse(window.brand_tag.visible)
        self.assertEqual(window._brand_gap.size, 0)
        self.assertEqual(window.levels(), {2})
        self.assertTrue(all(gap.size == 0 for gap in window._nav_gaps))
        self.assertTrue(window.account_chip.compact)
        self.assertTrue(window.download_chip.compact)

    def test_medium_width_shows_brand_with_tight_nav(self) -> None:
        window = _Harness(1220)
        window._apply_titlebar_mode()
        self.assertTrue(window.brand_name.visible)
        self.assertEqual(window._brand_gap.size, 18)
        self.assertEqual(window.levels(), {1})

    def test_wide_width_restores_regular_padding(self) -> None:
        window = _Harness(1300)
        window._apply_titlebar_mode()
        self.assertTrue(window.brand_name.visible)
        self.assertEqual(window.levels(), {0})
        self.assertTrue(window.account_chip.compact)

    def test_full_account_and_download_need_most_room(self) -> None:
        window = _Harness(1600)
        window._apply_titlebar_mode()
        self.assertEqual(window.levels(), {0})
        self.assertFalse(window.account_chip.compact)
        self.assertFalse(window.download_chip.compact)

    def test_boundary_widths_choose_the_narrower_level(self) -> None:
        cases = {
            1032: (2, False),  # 品牌收起，导航最紧凑
            1100: (3, True),   # 品牌保留，导航贴身
            1192: (2, True),   # 品牌保留，导航最紧凑
            1264: (1, True),   # 品牌保留，导航中档
            1524: (0, True),   # 品牌保留，导航常规
        }
        for width, (expected, brand) in cases.items():
            window = _Harness(width)
            window._apply_titlebar_mode()
            self.assertEqual(window.level(), expected, f"width={width}")
            self.assertEqual(
                window.brand_name.visible, brand, f"width={width} 品牌可见性"
            )


class NavDensityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from darkitten.ui import theme

        cls.app = QApplication.instance() or QApplication([])
        # 常规档位的内边距来自应用级 QSS，测试里要模拟同一套样式。
        cls._old_style = cls.app.styleSheet()
        cls.app.setStyleSheet(theme.stylesheet("dark"))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.app.setStyleSheet(cls._old_style)

    def test_density_narrows_padding_but_keeps_text_room(self) -> None:
        button = NavButton("游戏版本", "download", "#E8683F")
        button.ensurePolished()
        widths = []
        for level in (0, 1, 2):
            button.set_density(level)
            button.ensurePolished()
            widths.append(button.sizeHint().width())
        self.assertGreater(widths[0], widths[1])
        self.assertGreater(widths[1], widths[2])
        # 最紧凑档位仍要留出文字加 16px 图标的空间，标签才不会被裁。
        text = button.fontMetrics().horizontalAdvance("游戏版本")
        self.assertGreaterEqual(widths[2], text + 16)


if __name__ == "__main__":
    unittest.main()
