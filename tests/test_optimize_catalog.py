"""优化 Mod 目录回归测试：加载器分表、MC 版本区间与渲染器互斥。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.game_context import LoaderContext  # noqa: E402
from darkitten.optimize import build_optimization_plan, catalog_for  # noqa: E402


def _slugs(mods) -> set[str]:
    return {mod.slug for mod in mods}


class OptimizationCatalogTests(unittest.TestCase):
    def test_neoforge_1211_excludes_canary(self) -> None:
        slugs = _slugs(catalog_for("neoforge", "1.21.1"))
        self.assertNotIn("canary", slugs)
        self.assertTrue(
            {
                "embeddium",
                "sodium",
                "ferrite-core",
                "modernfix",
                "immediatelyfast",
                "entityculling",
            }
            <= slugs
        )

    def test_neoforge_catalog_never_lists_canary(self) -> None:
        # Canary 只有 Forge 构建，NeoForge 任何版本都不应该出现在目录里。
        self.assertNotIn("canary", _slugs(catalog_for("neoforge")))

    def test_forge_1211_only_keeps_supported(self) -> None:
        slugs = _slugs(catalog_for("forge", "1.21.1"))
        self.assertFalse(
            {
                "canary",
                "embeddium",
                "ferrite-core",
                "modernfix",
                "radium",
                "saturn",
            }
            & slugs
        )
        self.assertTrue(
            {"immediatelyfast", "entityculling", "ksyxis", "clumps"} <= slugs
        )

    def test_forge_1201_keeps_legacy_optimizations(self) -> None:
        slugs = _slugs(catalog_for("forge", "1.20.1"))
        self.assertTrue(
            {
                "canary",
                "embeddium",
                "ferrite-core",
                "modernfix",
                "radium",
                "saturn",
            }
            <= slugs
        )

    def test_snapshot_version_falls_back_to_full_catalog(self) -> None:
        slugs = _slugs(catalog_for("neoforge", "25w14a"))
        self.assertIn("embeddium", slugs)


class RendererExclusionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        mods = self.root / "mods"
        mods.mkdir()
        self.context = LoaderContext(
            version_id="1.21.1-NeoForge",
            launch_id="1.21.1-NeoForge",
            mc_version="1.21.1",
            loader="NeoForge",
            loader_key="neoforge",
            game_dir=self.root,
            mods_dir=mods,
            resourcepacks_dir=self.root / "resourcepacks",
            shaderpacks_dir=self.root / "shaderpacks",
            options_path=self.root / "options.txt",
        )

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _plan(self):
        config = mock.Mock()
        config.memory_for.return_value = 4096
        config.jvm_args_for.return_value = ""
        with (
            mock.patch(
                "darkitten.optimize.resolve_context",
                return_value=self.context,
            ),
            mock.patch("darkitten.optimize.detect_gpus", return_value=[]),
        ):
            return build_optimization_plan(
                self.context.version_id,
                config,
                [],
                total_ram_mb=16384,
            )

    def test_only_one_renderer_is_planned(self) -> None:
        plan = self._plan()
        renderers = [mod.slug for mod in plan.missing if mod.is_renderer]
        self.assertEqual(renderers, ["embeddium"])

    def test_existing_renderer_blocks_second_renderer(self) -> None:
        (self.context.mods_dir / "sodium-neoforge-0.6.0.jar").write_bytes(b"jar")
        plan = self._plan()
        self.assertIn("sodium", [mod.slug for mod in plan.present])
        self.assertNotIn("embeddium", [mod.slug for mod in plan.missing])

    def test_optifine_skips_all_renderers(self) -> None:
        (self.context.mods_dir / "OptiFine_1.21.1_HD_U_J1.jar").write_bytes(b"jar")
        plan = self._plan()
        self.assertEqual(
            [mod.slug for mod in plan.missing if mod.is_renderer], []
        )
        self.assertTrue(any("OptiFine" in item for item in plan.warnings))


if __name__ == "__main__":
    unittest.main()
