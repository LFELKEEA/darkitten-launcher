"""顶栏宽度取舍：多一个导航项不能把左上角品牌挤掉。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.ui.titlebar_layout import pick_titlebar_combo  # noqa: E402

# 真实字体实测值：十项导航在四个内边距档位下连按钮间距的宽度和，
# 品牌名 "Darkitten Launcher" 最小 131px。
NAV_NEED = (825, 745, 645, 605)
BRAND = 131
ACCOUNT = 159
DOWNLOAD = 196


def pick(width: int):
    return pick_titlebar_combo(width, BRAND, NAV_NEED, ACCOUNT, DOWNLOAD)


class TitlebarComboTests(unittest.TestCase):
    def test_wide_window_keeps_everything(self):
        brand, full_account, full_download, level = pick(1920)
        self.assertTrue(brand)
        self.assertTrue(full_account)
        self.assertTrue(full_download)
        self.assertEqual(level, 0)

    def test_added_nav_item_still_keeps_brand(self):
        # 150% 缩放的 1792 宽屏：逻辑宽约 1194，正是用户看到品牌消失的宽度。
        # 品牌保留，导航退到第 2 档（padding 6px）。
        brand, _account, _download, level = pick(1194)
        self.assertTrue(brand)
        self.assertEqual(level, 2)

    def test_narrow_window_keeps_brand_before_it_hides(self):
        # 1100 宽仍要保住品牌，导航用第 3 档（padding 4px）。
        brand, _account, _download, level = pick(1100)
        self.assertTrue(brand)
        self.assertEqual(level, 3)

    def test_brand_hides_only_on_the_narrowest_window(self):
        brand, _account, _download, _level = pick(980)
        self.assertFalse(brand)

    def test_brand_hiding_frees_room_for_nav(self):
        # 低于 1068 品牌实在放不下才收；收掉后导航回到更宽的档位。
        self.assertFalse(pick(1060)[0])
        self.assertEqual(pick(1060)[3], 1)
        self.assertTrue(pick(1070)[0])
        self.assertEqual(pick(1070)[3], 3)

    def test_narrow_measurements_fit(self):
        # 选中的组合必须真的装得下：留 1px 余量防止四舍五入误差。
        for width in (980, 1050, 1060, 1070, 1150, 1194, 1300, 1500):
            brand, full_account, full_download, level = pick(width)
            left = 63 + ((18 + BRAND) if brand else 0)
            right = 156
            right += ACCOUNT if full_account else 47
            right += DOWNLOAD if full_download else 48
            self.assertLessEqual(
                left + right + NAV_NEED[level], width + 1, width
            )


if __name__ == "__main__":
    unittest.main()
