"""智能画质推荐回归测试：显卡分档、分辨率、CPU、光影与目标帧率。"""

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

from darkitten.game_context import LoaderContext  # noqa: E402
from darkitten.optimize import (  # noqa: E402
    CpuInfo,
    GpuInfo,
    _parse_gpu_payload,
    adjust_graphics_options,
    build_graphics_plan,
    cpu_tier,
    graphics_profile,
    graphics_render_distance,
    gpu_integrated,
    gpu_tier,
    primary_gpu,
    recommend_graphics,
    screen_tier,
    shaders_enabled,
)


class GpuTierTests(unittest.TestCase):
    def test_rtx_models(self) -> None:
        self.assertEqual(gpu_tier(GpuInfo("NVIDIA GeForce RTX 4090")), "high")
        self.assertEqual(gpu_tier(GpuInfo("NVIDIA GeForce RTX 5090")), "high")
        self.assertEqual(gpu_tier(GpuInfo("NVIDIA GeForce RTX 4060")), "mid")
        self.assertEqual(gpu_tier(GpuInfo("NVIDIA GeForce RTX 3050")), "entry")

    def test_gtx_kept_at_mid_or_entry(self) -> None:
        self.assertEqual(gpu_tier(GpuInfo("NVIDIA GeForce GTX 1060 6GB")), "mid")
        self.assertEqual(gpu_tier(GpuInfo("NVIDIA GeForce GTX 1650")), "entry")

    def test_amd_models(self) -> None:
        self.assertEqual(gpu_tier(GpuInfo("AMD Radeon RX 7900 XTX")), "high")
        self.assertEqual(gpu_tier(GpuInfo("AMD Radeon RX 9070 XT")), "high")
        self.assertEqual(gpu_tier(GpuInfo("AMD Radeon RX 6600")), "mid")
        self.assertEqual(gpu_tier(GpuInfo("AMD Radeon RX 580 2048SP")), "entry")

    def test_integrated_gpu_detection(self) -> None:
        self.assertTrue(gpu_integrated(GpuInfo("Intel(R) UHD Graphics 620")))
        self.assertTrue(gpu_integrated(GpuInfo("AMD Radeon(TM) Graphics")))
        self.assertTrue(gpu_integrated(GpuInfo("Intel(R) Arc(TM) Graphics")))
        self.assertFalse(gpu_integrated(GpuInfo("NVIDIA GeForce RTX 4060")))
        self.assertFalse(gpu_integrated(GpuInfo("Intel(R) Arc(TM) A770 Graphics")))
        self.assertFalse(gpu_integrated(GpuInfo("AMD Radeon RX 6600")))

    def test_primary_gpu_prefers_discrete(self) -> None:
        gpus = [
            GpuInfo("Intel(R) UHD Graphics 620", kind="intel"),
            GpuInfo("NVIDIA GeForce RTX 4060", kind="nvidia", vram_mb=8192),
        ]
        picked = primary_gpu(gpus)
        self.assertIsNotNone(picked)
        self.assertEqual(picked.name, "NVIDIA GeForce RTX 4060")

    def test_primary_gpu_without_discrete_uses_integrated(self) -> None:
        picked = primary_gpu([GpuInfo("Intel(R) UHD Graphics 620", kind="intel")])
        self.assertIsNotNone(picked)
        self.assertTrue(gpu_integrated(picked))


class CpuScreenTierTests(unittest.TestCase):
    def test_cpu_tiers(self) -> None:
        self.assertEqual(cpu_tier(CpuInfo("i7-12700H", 20)), "high")
        self.assertEqual(cpu_tier(CpuInfo("AMD Ryzen 5 5600X", 12)), "mid")
        self.assertEqual(cpu_tier(CpuInfo("Intel(R) Celeron(R) N5105", 4)), "low")
        self.assertEqual(cpu_tier(CpuInfo("", 20)), "high")
        self.assertEqual(cpu_tier(None), "unknown")

    def test_screen_tiers(self) -> None:
        self.assertEqual(screen_tier(1920, 1080), "1080p")
        self.assertEqual(screen_tier(2560, 1440), "1440p")
        self.assertEqual(screen_tier(2560, 1600), "1440p")
        self.assertEqual(screen_tier(3840, 2160), "4k")
        self.assertEqual(screen_tier(1366, 768), "720p")
        self.assertEqual(screen_tier(0, 0), "")


class RecommendGraphicsTests(unittest.TestCase):
    def test_high_gpu_4k_shaders_keeps_quality(self) -> None:
        advice = recommend_graphics(
            [GpuInfo("NVIDIA GeForce RTX 4090", vram_mb=24576)],
            total_ram_mb=32768,
            screen=(3840, 2160),
            cpu=CpuInfo("i9-13900K", 32),
            shaders=True,
            target_fps=144,
        )
        self.assertEqual(advice.profile, "quality")

    def test_integrated_gpu_gets_performance(self) -> None:
        advice = recommend_graphics(
            [GpuInfo("Intel(R) UHD Graphics 620", kind="intel")],
            total_ram_mb=16384,
            screen=(1920, 1080),
            cpu=CpuInfo("i5-8250U", 8),
            target_fps=60,
        )
        self.assertEqual(advice.profile, "performance")
        self.assertTrue(any("核显" in item for item in advice.reasons))

    def test_integrated_never_reaches_quality(self) -> None:
        advice = recommend_graphics(
            [GpuInfo("Intel(R) UHD Graphics 620", kind="intel")],
            total_ram_mb=16384,
            screen=(1920, 1080),
            cpu=CpuInfo("i5-8250U", 8),
            target_fps=30,
            preference="quality",
        )
        self.assertEqual(advice.profile, "balanced")

    def test_heavy_modpack_and_144hz_lower_profile(self) -> None:
        base = recommend_graphics(
            [GpuInfo("NVIDIA GeForce RTX 4060", vram_mb=8192)],
            total_ram_mb=16384,
            screen=(1920, 1080),
            cpu=CpuInfo("i7-12700H", 20),
            target_fps=60,
        )
        heavy = recommend_graphics(
            [GpuInfo("NVIDIA GeForce RTX 4060", vram_mb=8192)],
            total_ram_mb=16384,
            screen=(1920, 1080),
            cpu=CpuInfo("i7-12700H", 20),
            target_fps=144,
            mod_count=160,
        )
        self.assertEqual(base.profile, "quality")
        self.assertEqual(heavy.profile, "performance")

    def test_smooth_preference_lowers_one_step(self) -> None:
        auto = recommend_graphics(
            [GpuInfo("NVIDIA GeForce RTX 4060", vram_mb=8192)],
            total_ram_mb=16384,
            screen=(1920, 1080),
        )
        smooth = recommend_graphics(
            [GpuInfo("NVIDIA GeForce RTX 4060", vram_mb=8192)],
            total_ram_mb=16384,
            screen=(1920, 1080),
            preference="smooth",
        )
        self.assertEqual(auto.profile, "quality")
        self.assertEqual(smooth.profile, "balanced")

    def test_fps_history_marked_unavailable(self) -> None:
        advice = recommend_graphics([GpuInfo("NVIDIA GeForce RTX 4060")])
        self.assertTrue(any("历史帧率：不可用" in item for item in advice.unavailable))

    def test_no_gpu_reports_unavailable(self) -> None:
        advice = recommend_graphics([])
        self.assertEqual(advice.profile, "balanced")
        self.assertTrue(any("显卡信息：不可用" in item for item in advice.unavailable))


class RenderDistanceTests(unittest.TestCase):
    def test_shader_limits(self) -> None:
        self.assertEqual(
            graphics_render_distance("quality", shaders=True), 12
        )
        self.assertEqual(
            graphics_render_distance("balanced", shaders=True), 8
        )
        self.assertEqual(
            graphics_render_distance("performance", shaders=True), 6
        )

    def test_4k_quality_clamped_for_non_high_gpu(self) -> None:
        self.assertEqual(
            graphics_render_distance("quality", screen_name="4k", gpu="mid"), 12
        )
        self.assertEqual(
            graphics_render_distance("quality", screen_name="4k", gpu="high"), 16
        )

    def test_modpack_reduces_distance(self) -> None:
        self.assertEqual(graphics_render_distance("quality", mod_count=130), 14)
        self.assertEqual(graphics_render_distance("quality", mod_count=70), 15)


class AdjustOptionsTests(unittest.TestCase):
    def test_target_fps_overrides_max_fps(self) -> None:
        options = adjust_graphics_options(
            graphics_profile("balanced"), target_fps=60
        )
        self.assertEqual(options["maxFps"], "60")

    def test_unlimited_fps_forces_zero_on_capped_profile(self) -> None:
        # 流畅档默认上限 120，选择“不限制”后要明确写成 0。
        options = adjust_graphics_options(
            graphics_profile("performance"), unlimited_fps=True
        )
        self.assertEqual(options["maxFps"], "0")

    def test_unlimited_fps_wins_over_numeric_target(self) -> None:
        options = adjust_graphics_options(
            graphics_profile("balanced"), target_fps=60, unlimited_fps=True
        )
        self.assertEqual(options["maxFps"], "0")

    def test_render_distance_adjusts_simulation(self) -> None:
        options = adjust_graphics_options(
            graphics_profile("balanced"), render_distance=8
        )
        self.assertEqual(options["renderDistance"], "8")
        self.assertEqual(options["simulationDistance"], "6")

    def test_old_version_drops_simulation_distance(self) -> None:
        options = adjust_graphics_options(
            graphics_profile("balanced"), mc_version="1.16.5"
        )
        self.assertNotIn("simulationDistance", options)
        modern = adjust_graphics_options(
            graphics_profile("balanced"), mc_version="1.21.1"
        )
        self.assertIn("simulationDistance", modern)


class GpuPayloadTests(unittest.TestCase):
    def test_registry_vram_overrides_truncated_adapter_ram(self) -> None:
        payload = json.dumps(
            {
                "gpus": [
                    {"Name": "NVIDIA GeForce RTX 4060", "AdapterRAM": 4293918720}
                ],
                "vram": [
                    {"Name": "NVIDIA GeForce RTX 4060", "Size": 8589934592}
                ],
            }
        )
        gpus = _parse_gpu_payload(payload)
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0].vram_mb, 8192)

    def test_old_payload_array_still_supported(self) -> None:
        payload = json.dumps([{"Name": "Intel(R) UHD Graphics 620", "AdapterRAM": 0}])
        gpus = _parse_gpu_payload(payload)
        self.assertEqual(len(gpus), 1)
        self.assertTrue(gpus[0].integrated)

    def test_absurd_registry_size_is_ignored(self) -> None:
        payload = json.dumps(
            {
                "gpus": [{"Name": "AMD Radeon RX 6600", "AdapterRAM": 0}],
                "vram": [{"Name": "AMD Radeon RX 6600", "Size": 2 ** 40}],
            }
        )
        gpus = _parse_gpu_payload(payload)
        self.assertEqual(gpus[0].vram_mb, 0)


class ShaderDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _write_iris(self, text: str) -> None:
        path = self.root / "config" / "iris.properties"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_enabled_with_pack(self) -> None:
        self._write_iris("enableShaders=true\nshaderPack=Complementary.zip\n")
        self.assertTrue(shaders_enabled(self.root))

    def test_disabled_or_empty_pack(self) -> None:
        self._write_iris("enableShaders=false\nshaderPack=Complementary.zip\n")
        self.assertFalse(shaders_enabled(self.root))
        self._write_iris("enableShaders=true\nshaderPack=(off)\n")
        self.assertFalse(shaders_enabled(self.root))
        self.assertFalse(shaders_enabled(self.root / "missing"))


class BuildGraphicsPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        mods = self.root / "mods"
        mods.mkdir()
        self.context = LoaderContext(
            version_id="1.21.1-Fabric",
            launch_id="1.21.1-Fabric",
            mc_version="1.21.1",
            loader="Fabric",
            loader_key="fabric",
            game_dir=self.root,
            mods_dir=mods,
            resourcepacks_dir=self.root / "resourcepacks",
            shaderpacks_dir=self.root / "shaderpacks",
            options_path=self.root / "options.txt",
        )

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _plan(self, profile_key="", **kwargs):
        config = mock.Mock()
        with (
            mock.patch(
                "darkitten.optimize.resolve_context",
                return_value=self.context,
            ),
            mock.patch(
                "darkitten.optimize.detect_gpus",
                return_value=[GpuInfo("NVIDIA GeForce RTX 4060", 8192, "nvidia")],
            ),
            mock.patch(
                "darkitten.optimize.detect_cpu",
                return_value=CpuInfo("12th Gen Intel(R) Core(TM) i7-12700H", 20),
            ),
            mock.patch("darkitten.optimize.screen_size", return_value=(1920, 1080)),
            mock.patch("darkitten.optimize.system_memory_mb", return_value=16384),
        ):
            return build_graphics_plan(
                self.context.version_id, config, [], profile_key, **kwargs
            )

    def test_follows_recommendation_and_target_fps(self) -> None:
        plan = self._plan(target_fps=60)
        self.assertEqual(plan.recommended_profile, "quality")
        self.assertEqual(plan.profile.key, "quality")
        self.assertEqual(plan.profile.options["maxFps"], "60")
        self.assertEqual(plan.target_fps, 60)
        self.assertTrue(plan.advice.reasons)

    def test_manual_profile_keeps_options_for_selected_profile(self) -> None:
        plan = self._plan("performance", target_fps=144)
        self.assertEqual(plan.profile.key, "performance")
        self.assertEqual(plan.profile.options["maxFps"], "144")
        self.assertEqual(plan.profile.options["renderDistance"], "6")

    def test_unlimited_fps_plan_writes_zero_and_explains(self) -> None:
        plan = self._plan("performance", unlimited_fps=True)
        self.assertEqual(plan.profile.options["maxFps"], "0")
        self.assertIn("帧率不设上限", plan.advice.reasons)

    def test_shaders_are_detected_from_iris_config(self) -> None:
        path = self.root / "config" / "iris.properties"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("enableShaders=true\nshaderPack=Complementary.zip\n", encoding="utf-8")
        plan = self._plan()
        self.assertTrue(plan.shaders_enabled)
        self.assertEqual(plan.recommended_profile, "balanced")
        self.assertEqual(plan.profile.options["renderDistance"], "8")


if __name__ == "__main__":
    unittest.main()
