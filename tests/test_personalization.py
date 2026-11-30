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

    def test_background_texture_is_validated(self) -> None:
        self.assertEqual(
            self._load_with({"background_texture": "grid"}).background_texture, "grid"
        )
        self.assertEqual(
            self._load_with({"background_texture": "sparkle"}).background_texture,
            "none",
        )
        self.assertEqual(
            self._load_with({"background_texture_opacity": 999})
            .background_texture_opacity,
            100,
        )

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

    def test_light_and_dark_keep_neutral_colors(self) -> None:
        theme.set_current("light", "ocean")
        light_bg = theme.colors()["bg"]
        theme.set_current("dark", "ocean")
        dark_bg = theme.colors()["bg"]
        self.assertNotEqual(light_bg, dark_bg)
        self.assertEqual(light_bg, theme.LIGHT["bg"])
        self.assertEqual(dark_bg, theme.DARK["bg"])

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

    def test_texture_names_match_config(self) -> None:
        from darkitten.config import BACKGROUND_TEXTURES
        from darkitten.ui import wallpaper

        self.assertEqual(set(wallpaper.TEXTURES), set(BACKGROUND_TEXTURES))

    def test_texture_pixmap_is_cached(self) -> None:
        from darkitten.ui import wallpaper

        wallpaper.clear_cache()
        first = wallpaper._texture_pixmap("grid")
        second = wallpaper._texture_pixmap("grid")
        self.assertIs(first, second)
        self.assertIsNone(wallpaper._texture_pixmap("none"))
        self.assertIsNone(wallpaper._texture_pixmap("nope"))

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


if __name__ == "__main__":
    unittest.main()
