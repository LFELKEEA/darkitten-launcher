"""版本显示名称与加载器标签的单元测试（不显示窗口）。"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.config import Config  # noqa: E402
from darkitten.ui.main_window import MainWindow  # noqa: E402
from darkitten.versions import VersionSummary  # noqa: E402


def fake_main(summaries, *loader_pairs) -> SimpleNamespace:
    config = Config()
    for game_id, profile_id in loader_pairs:
        config.bind_loader(game_id, profile_id)
    holder = SimpleNamespace(versions=list(summaries), config=config)
    holder.version_display = lambda vid: MainWindow.version_display(holder, vid)
    holder.version_label = lambda s: MainWindow.version_label(holder, s)
    holder.loader_profile_for = lambda vid: MainWindow.loader_profile_for(holder, vid)
    return holder


class VersionDisplayTests(unittest.TestCase):
    def test_custom_name_wins_over_id(self) -> None:
        main = fake_main([])
        main.config.set_version_name("1.21.4", "周末生存")
        self.assertEqual(main.version_display("1.21.4"), "周末生存")

    def test_missing_name_falls_back_to_id(self) -> None:
        main = fake_main([])
        self.assertEqual(main.version_display("1.21.4"), "1.21.4")

    def test_blank_id_returns_empty(self) -> None:
        main = fake_main([])
        self.assertEqual(main.version_display(""), "")

    def test_label_shows_custom_name_and_bound_loader(self) -> None:
        game = VersionSummary(
            id="1.21.1", base_id="1.21.1", type="release", is_loader_profile=False
        )
        profile = VersionSummary(
            id="neoforge-21.1.267",
            base_id="1.21.1",
            type="release",
            loader="NeoForge",
            is_loader_profile=True,
        )
        main = fake_main([game, profile], ("1.21.1", "neoforge-21.1.267"))
        main.config.set_version_name("1.21.1", "宝可梦")

        label = main.version_label(game)
        self.assertIn("宝可梦", label)
        self.assertIn("NeoForge", label)
        self.assertNotIn("正式版", label)
        self.assertIn("1.21.1", label)

    def test_label_without_loader_uses_type_name(self) -> None:
        game = VersionSummary(id="1.21.11", base_id="1.21.11", type="release")
        main = fake_main([game])
        self.assertEqual(main.version_label(game), "1.21.11 · 正式版")

    def test_binding_to_other_base_is_ignored(self) -> None:
        game = VersionSummary(id="1.21.11", base_id="1.21.11")
        profile = VersionSummary(
            id="neoforge-21.1.267",
            base_id="1.21.1",
            loader="NeoForge",
            is_loader_profile=True,
        )
        main = fake_main([game, profile], ("1.21.11", "neoforge-21.1.267"))
        self.assertIsNone(main.loader_profile_for("1.21.11"))
        self.assertNotIn("NeoForge", main.version_label(game))

    def test_loader_profile_itself_is_not_bindable(self) -> None:
        profile = VersionSummary(
            id="fabric-loader-0.19.5-1.21.11",
            base_id="1.21.11",
            loader="Fabric",
            is_loader_profile=True,
        )
        main = fake_main([profile])
        self.assertIsNone(main.loader_profile_for(profile.id))

    def test_builtin_loader_version_is_not_bindable(self) -> None:
        game = VersionSummary(
            id="1.21.11-Fabric 0.19.5", base_id="1.21.11", loader="Fabric"
        )
        profile = VersionSummary(
            id="fabric-loader-0.19.5-1.21.11",
            base_id="1.21.11",
            loader="Fabric",
            is_loader_profile=True,
        )
        main = fake_main([game, profile], ("1.21.11-Fabric 0.19.5", profile.id))
        self.assertIsNone(main.loader_profile_for(game.id))
        self.assertEqual(main.version_label(game), "1.21.11-Fabric 0.19.5 · Fabric")


if __name__ == "__main__":
    unittest.main()
