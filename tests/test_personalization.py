"""个性化配置与主题配色的单元测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import config as config_module  # noqa: E402
from darkitten.config import Config, THEME_PALETTES  # noqa: E402
from darkitten.ui import theme  # noqa: E402


class PersonalizationConfigTests(unittest.TestCase):
    def test_defaults(self) -> None:
        config = Config()
        self.assertEqual(config.mod_page_size, 20)
        self.assertEqual(config.theme_palette, "sakura")
        self.assertEqual(config.background_image, "")
        self.assertEqual(config.background_mode, "cover")
        self.assertEqual(config.background_opacity, 28)
        self.assertTrue(config.launch_background)

    def _load_with(self, payload: dict) -> Config:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with mock.patch.object(config_module, "CONFIG_PATH", path):
                return Config.load()

    def test_page_size_is_clamped(self) -> None:
        self.assertEqual(self._load_with({"mod_page_size": 5}).mod_page_size, 10)
        self.assertEqual(self._load_with({"mod_page_size": 999}).mod_page_size, 100)
        self.assertEqual(self._load_with({"mod_page_size": "abc"}).mod_page_size, 20)

    def test_unknown_palette_falls_back(self) -> None:
        self.assertEqual(
            self._load_with({"theme_palette": "neon"}).theme_palette, "sakura"
        )
        self.assertEqual(
            self._load_with({"theme_palette": "ocean"}).theme_palette, "ocean"
        )

    def test_background_mode_is_validated(self) -> None:
        self.assertEqual(
            self._load_with({"background_mode": "zoom"}).background_mode, "cover"
        )
        self.assertEqual(
            self._load_with({"background_mode": "contain"}).background_mode, "contain"
        )
        # 平铺已经移除，老配置统一迁移到铺满裁切。
        self.assertEqual(
            self._load_with({"background_mode": "tile"}).background_mode, "cover"
        )

    def test_opacity_is_clamped(self) -> None:
        self.assertEqual(
            self._load_with({"background_opacity": -20}).background_opacity, 0
        )
        self.assertEqual(
            self._load_with({"background_opacity": 500}).background_opacity, 100
        )

    def test_background_tuning_is_clamped(self) -> None:
        config = self._load_with(
            {"background_zoom": 900, "background_x": -5, "background_y": 300}
        )
        self.assertEqual(config.background_zoom, 200)
        self.assertEqual(config.background_x, 0)
        self.assertEqual(config.background_y, 100)
        self.assertEqual(self._load_with({"background_zoom": 10}).background_zoom, 50)

    def test_accent_and_surface_are_validated(self) -> None:
        self.assertEqual(
            self._load_with({"theme_accent": "#FF7A9C"}).theme_accent.upper(),
            "#FF7A9C",
        )
        self.assertEqual(self._load_with({"theme_accent": "red"}).theme_accent, "")
        self.assertEqual(
            self._load_with({"surface_opacity": 5}).surface_opacity, 40
        )
        self.assertEqual(
            self._load_with({"surface_opacity": 500}).surface_opacity, 100
        )


class PaletteTests(unittest.TestCase):
    def tearDown(self) -> None:
        theme.set_current("dark", "sakura")

    def test_every_config_palette_exists_in_theme(self) -> None:
        for palette_id in THEME_PALETTES:
            self.assertIn(palette_id, theme.PALETTES)
            self.assertEqual(
                theme.PALETTES[palette_id]["name"], THEME_PALETTES[palette_id]
            )

    def test_palette_changes_accent(self) -> None:
        accents = set()
        for palette_id in theme.palette_ids():
            theme.set_current("dark", palette_id)
            accents.add(theme.colors()["accent"])
        self.assertEqual(len(accents), len(theme.palette_ids()))

    def test_unknown_palette_uses_sakura(self) -> None:
        theme.set_current("dark", "no-such-palette")
        self.assertEqual(theme.current_palette(), "sakura")
        self.assertEqual(theme.colors("dark", "sakura")["accent"], theme.colors()["accent"])

    def test_palette_switches_whole_ui_not_only_accent(self) -> None:
        sakura_bg = theme.colors("light", "sakura")["bg"]
        ocean = theme.colors("light", "ocean")
        self.assertNotEqual(ocean["bg"], sakura_bg)
        self.assertNotEqual(ocean["card2"], theme.colors("light", "sakura")["card2"])
        # 派生的中性色也必须跟着底色走，不能残留上一套配色的粉色系。
        self.assertNotEqual(ocean["border"], theme.colors("light", "sakura")["border"])

    def test_every_palette_has_readable_text(self) -> None:
        for palette_id in theme.palette_ids():
            for name in ("light", "dark"):
                colors = theme.colors(name, palette_id)
                contrast = abs(
                    sum(theme._to_rgb(colors["text"]))
                    - sum(theme._to_rgb(colors["bg"]))
                )
                self.assertGreater(contrast, 180, f"{palette_id}/{name}")
                self.assertGreater(
                    abs(
                        sum(theme._to_rgb(colors["accent"]))
                        - sum(theme._to_rgb(colors["bg"]))
                    ),
                    90,
                    f"{palette_id}/{name}",
                )

    def test_light_and_dark_differ_per_palette(self) -> None:
        for palette_id in theme.palette_ids():
            light_bg = theme.colors("light", palette_id)["bg"]
            dark_bg = theme.colors("dark", palette_id)["bg"]
            self.assertNotEqual(light_bg, dark_bg, palette_id)
            self.assertGreater(
                sum(theme._to_rgb(light_bg)), sum(theme._to_rgb(dark_bg)), palette_id
            )

    def test_light_palette_variant_is_applied(self) -> None:
        self.assertNotEqual(
            theme.colors("light", "ocean")["accent"],
            theme.colors("dark", "ocean")["accent"],
        )


class AccentTests(unittest.TestCase):
    def tearDown(self) -> None:
        theme.set_current("dark", "sakura", "")

    def test_custom_accent_overrides_palette(self) -> None:
        derived = theme.colors("dark", "sakura", "#3AAFA9")
        self.assertEqual(derived["accent"], "#3AAFA9")
        self.assertNotEqual(derived["accent"], theme.colors("dark", "sakura")["accent"])

    def test_derived_colors_stay_within_gamut(self) -> None:
        derived = theme.derive_accent("#3AAFA9", "dark", theme.DARK)
        for key in ("accent_hover", "accent_soft", "accent_border", "hero_a"):
            self.assertTrue(theme.is_hex_color(derived[key]), key)
        # hero 系列是给深色主视觉打底的，必须比强调色更暗。
        self.assertLess(
            sum(theme._to_rgb(derived["hero_a"])),
            sum(theme._to_rgb(derived["accent"])),
        )

    def test_invalid_accent_is_ignored(self) -> None:
        self.assertEqual(theme.derive_accent("teal", "dark", theme.DARK), {})
        theme.set_current("dark", "sakura", "teal")
        self.assertEqual(theme.current_accent(), "")

    def test_surface_opacity_turns_panels_into_rgba(self) -> None:
        sheet = theme.stylesheet("dark", "sakura", "", 70)
        # #Root 必须保持不透明，否则整个窗口会连背景一起变透明。
        root_block = sheet.split("#Root {", 1)[1].split("}", 1)[0]
        self.assertNotIn("rgba(", root_block)
        opaque = theme.stylesheet("dark", "sakura", "", 100)
        self.assertGreater(sheet.count("rgba("), opaque.count("rgba("))
        card_block = sheet.split("#Card {", 1)[1].split("}", 1)[0]
        self.assertIn("rgba(", card_block)


class WallpaperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import os

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _paint(self, **kwargs):
        """直接画到 QImage 上：QImage 同时是 paint device，可以当 widget 传。"""
        from PySide6.QtGui import QColor, QImage
        from darkitten.ui import wallpaper

        wallpaper.clear_cache()
        image = QImage(80, 40, QImage.Format_ARGB32)
        image.fill(QColor("#FF0000"))
        canvas = QImage(200, 100, QImage.Format_ARGB32)
        canvas.fill(QColor("#00FF00"))
        wallpaper.paint_background(
            canvas, image, kwargs.pop("mode", "cover"), 100, QColor("#000000"), **kwargs
        )
        return canvas

    def test_tile_mode_is_gone(self) -> None:
        from darkitten.ui import wallpaper

        self.assertNotIn("tile", wallpaper.MODES)
        self.assertEqual(set(wallpaper.MODES), {"cover", "contain"})

    def test_texture_feature_is_removed(self) -> None:
        from darkitten.config import Config
        from darkitten.ui import wallpaper

        self.assertFalse(hasattr(wallpaper, "TEXTURES"))
        self.assertFalse(hasattr(wallpaper, "_texture_pixmap"))
        self.assertFalse(hasattr(Config(), "background_texture"))
        self.assertFalse(hasattr(Config(), "background_texture_opacity"))

    def test_vertical_offset_moves_the_image(self) -> None:
        from PySide6.QtGui import QColor, QImage
        from darkitten.ui import wallpaper

        wallpaper.clear_cache()
        image = QImage(80, 40, QImage.Format_ARGB32)
        image.fill(QColor("#FF0000"))
        canvas = QImage(200, 200, QImage.Format_ARGB32)
        canvas.fill(QColor("#00FF00"))
        wallpaper.paint_background(
            canvas, image, "contain", 100, QColor("#000000"), offset_y=100
        )
        # 贴底：顶部应该是底色，底部是原图。
        self.assertEqual(QColor(canvas.pixel(100, 5)).name(), "#00ff00")
        self.assertEqual(QColor(canvas.pixel(100, 195)).name(), "#ff0000")

    def test_centered_offset_by_default(self) -> None:
        from PySide6.QtGui import QColor, QImage
        from darkitten.ui import wallpaper

        wallpaper.clear_cache()
        image = QImage(80, 40, QImage.Format_ARGB32)
        image.fill(QColor("#FF0000"))
        canvas = QImage(200, 200, QImage.Format_ARGB32)
        canvas.fill(QColor("#00FF00"))
        wallpaper.paint_background(canvas, image, "contain", 100, QColor("#000000"))
        self.assertEqual(QColor(canvas.pixel(100, 5)).name(), "#00ff00")
        self.assertEqual(QColor(canvas.pixel(100, 100)).name(), "#ff0000")

    def test_zoom_shrinks_the_image(self) -> None:
        from PySide6.QtGui import QColor, QImage
        from darkitten.ui import wallpaper

        wallpaper.clear_cache()
        image = QImage(80, 40, QImage.Format_ARGB32)
        image.fill(QColor("#FF0000"))
        canvas = QImage(200, 200, QImage.Format_ARGB32)
        canvas.fill(QColor("#00FF00"))
        wallpaper.paint_background(
            canvas, image, "contain", 100, QColor("#000000"), zoom=50
        )
        # 缩到一半后左右也会留出底色。
        self.assertEqual(QColor(canvas.pixel(2, 100)).name(), "#00ff00")
        self.assertEqual(QColor(canvas.pixel(100, 100)).name(), "#ff0000")


class SliderUsabilityTests(unittest.TestCase):
    """滑块要够长才好拖：以前三个背景滑块挤在一行，各只有 120px。"""

    @classmethod
    def setUpClass(cls) -> None:
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def _page(self):
        from darkitten.ui.main_window import MainWindow
        from darkitten.ui.pages.settings import SettingsPage

        window = MainWindow()
        window.resize(1180, 820)
        window.apply_theme("light", "sakura")
        window.show()
        window.switch_page("settings")
        self.app.processEvents()
        return window.findChildren(SettingsPage)[0]

    def test_background_sliders_get_most_of_the_row(self) -> None:
        page = self._page()
        for attr in ("bg_zoom_slider", "bg_x_slider", "bg_y_slider"):
            slider = getattr(page, attr)
            # 整行宽度约 1170，以前只有 120。
            self.assertGreater(slider.width(), 600, attr)

    def test_opacity_sliders_are_not_squeezed(self) -> None:
        page = self._page()
        for attr in ("surface_slider", "wallpaper_opacity"):
            slider = getattr(page, attr)
            self.assertGreater(slider.width(), 600, attr)

    def test_slider_handle_is_big_enough_to_grab(self) -> None:
        page = self._page()
        # 15px 的高度加上 15px 的把手，实际可点区域太小。
        self.assertGreaterEqual(page.bg_zoom_slider.height(), 24)
        self.assertGreaterEqual(page.surface_slider.height(), 24)

    def test_dragging_opacity_does_not_rebuild_theme(self) -> None:
        page = self._page()
        applied: list[tuple] = []
        saved: list[int] = []
        page.main.apply_theme = lambda *a, **k: applied.append(a)
        page.main.config.save = lambda *a, **k: saved.append(1)
        page.surface_slider.setSliderDown(True)
        page.surface_slider.setValue(70)
        self.app.processEvents()
        # 拖动过程中绝不能重建全局样式表，否则每次停顿都会卡一下。
        self.assertEqual(applied, [])
        self.assertFalse(page._surface_timer.isActive())
        page.surface_slider.setSliderDown(False)
        self.app.processEvents()
        self.assertEqual(len(applied), 1)
        self.assertTrue(saved)

    def test_dragging_background_uses_fast_preview(self) -> None:
        page = self._page()
        page.main.config.save = lambda *a, **k: None
        page.bg_zoom_slider.setSliderDown(True)
        page.bg_zoom_slider.setValue(140)
        self.assertTrue(page.main._bg_preview_fast)
        page.bg_zoom_slider.setSliderDown(False)
        self.assertFalse(page.main._bg_preview_fast)


if __name__ == "__main__":
    unittest.main()
