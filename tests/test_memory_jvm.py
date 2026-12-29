"""智能内存推荐与 JVM 版本适配回归测试。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import game_health, optimize, server_optimize  # noqa: E402
from darkitten.game_context import LoaderContext  # noqa: E402


class RecommendMemoryTests(unittest.TestCase):
    def test_available_memory_tightens_budget(self) -> None:
        value = optimize.recommend_memory_mb(
            16384, 0, "fabric", available_ram_mb=6144
        )
        self.assertLessEqual(value, 2868)
        self.assertEqual(value % 512, 0)

    def test_shared_gpu_cuts_budget(self) -> None:
        value = optimize.recommend_memory_mb(
            8192, 100, "fabric", shared_gpu_mb=1024
        )
        self.assertEqual(value, 3072)

    def test_oom_history_adds_one_step(self) -> None:
        base = optimize.recommend_memory_mb(16384, 0, "fabric")
        bumped = optimize.recommend_memory_mb(
            16384, 0, "fabric", oom_history=True
        )
        self.assertEqual(base, 3072)
        self.assertEqual(bumped, 3584)

    def test_unknown_available_keeps_old_formula(self) -> None:
        self.assertEqual(optimize.recommend_memory_mb(8192, 0, ""), 2048)


class IntegratedGpuTests(unittest.TestCase):
    def test_intel_uhd_is_shared(self) -> None:
        gpu = optimize.GpuInfo(name="Intel(R) UHD Graphics 630", kind="intel")
        self.assertEqual(optimize.integrated_gpu_shared_mb([gpu]), 1024)

    def test_intel_arc_is_discrete(self) -> None:
        gpu = optimize.GpuInfo(name="Intel(R) Arc(TM) A770", kind="intel")
        self.assertEqual(optimize.integrated_gpu_shared_mb([gpu]), 0)

    def test_amd_apu_is_shared(self) -> None:
        gpu = optimize.GpuInfo(name="AMD Radeon(TM) Graphics", kind="amd")
        self.assertEqual(optimize.integrated_gpu_shared_mb([gpu]), 1024)

    def test_amd_rx_is_discrete(self) -> None:
        gpu = optimize.GpuInfo(name="AMD Radeon RX 6600", kind="amd")
        self.assertEqual(optimize.integrated_gpu_shared_mb([gpu]), 0)

    def test_nvidia_is_discrete(self) -> None:
        gpu = optimize.GpuInfo(name="NVIDIA GeForce RTX 4060", kind="nvidia")
        self.assertEqual(optimize.integrated_gpu_shared_mb([gpu]), 0)


class OutOfMemoryHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def test_latest_log_detected(self) -> None:
        logs = self.root / "logs"
        logs.mkdir()
        (logs / "latest.log").write_text(
            "java.lang.OutOfMemoryError: Java heap space\n", encoding="utf-8"
        )
        self.assertTrue(optimize.recent_out_of_memory(self.root))

    def test_clean_log_is_false(self) -> None:
        logs = self.root / "logs"
        logs.mkdir()
        (logs / "latest.log").write_text("Done (12.3s)!\n", encoding="utf-8")
        self.assertFalse(optimize.recent_out_of_memory(self.root))

    def test_crash_report_detected(self) -> None:
        reports = self.root / "crash-reports"
        reports.mkdir()
        (reports / "crash-2026-12-29.txt").write_text(
            "java.lang.OutOfMemoryError: Java heap space\n", encoding="utf-8"
        )
        self.assertTrue(optimize.recent_out_of_memory(self.root))

    def test_game_health_helper(self) -> None:
        self.assertTrue(
            game_health.out_of_memory_in_text("Caused by: OutOfMemoryError")
        )
        self.assertFalse(game_health.out_of_memory_in_text("all good"))


class JvmAdaptationTests(unittest.TestCase):
    def test_unknown_major_keeps_args(self) -> None:
        adapted = optimize.adapt_jvm_args(["-XX:+UseZGC"], 0)
        self.assertEqual(adapted.args, ["-XX:+UseZGC"])
        self.assertFalse(adapted.changed)

    def test_zgc_dropped_on_java8(self) -> None:
        adapted = optimize.adapt_jvm_args(["-XX:+UseZGC", "-Xmx4G"], 8)
        self.assertEqual(adapted.args, ["-Xmx4G"])
        self.assertTrue(any("ZGC" in note for note in adapted.notes))

    def test_zgc_gets_unlock_on_java11(self) -> None:
        adapted = optimize.adapt_jvm_args(["-XX:+UseZGC"], 11)
        self.assertEqual(adapted.args[0], "-XX:+UnlockExperimentalVMOptions")
        self.assertIn("-XX:+UseZGC", adapted.args)

    def test_existing_unlock_not_duplicated(self) -> None:
        adapted = optimize.adapt_jvm_args(
            ["-XX:+UnlockExperimentalVMOptions", "-XX:+UseZGC"], 11
        )
        self.assertEqual(
            adapted.args.count("-XX:+UnlockExperimentalVMOptions"), 1
        )

    def test_generational_zgc_needs_java21(self) -> None:
        self.assertEqual(
            optimize.adapt_jvm_args(["-XX:+ZGenerational"], 17).args, []
        )
        self.assertIn(
            "-XX:+ZGenerational",
            optimize.adapt_jvm_args(["-XX:+ZGenerational"], 21).args,
        )

    def test_cms_removed_after_java13(self) -> None:
        flag = "-XX:+UseConcMarkSweepGC"
        self.assertEqual(optimize.adapt_jvm_args([flag], 13).args, [flag])
        self.assertEqual(optimize.adapt_jvm_args([flag], 14).args, [])

    def test_perm_size_removed_after_java8(self) -> None:
        flag = "-XX:MaxPermSize=256m"
        self.assertEqual(optimize.adapt_jvm_args([flag], 8).args, [flag])
        self.assertEqual(optimize.adapt_jvm_args([flag], 17).args, [])

    def test_recommended_args_valid_on_java8(self) -> None:
        text = optimize.recommended_jvm_args(8)
        self.assertIn("-XX:+UseG1GC", text)
        self.assertIn("-XX:+UnlockExperimentalVMOptions", text)

    def test_recommended_args_stable_across_versions(self) -> None:
        self.assertEqual(
            optimize.recommended_jvm_args(8),
            optimize.recommended_jvm_args(21),
        )


class ServerMemoryTests(unittest.TestCase):
    def test_available_memory_tightens_server(self) -> None:
        self.assertEqual(
            server_optimize.recommend_server_memory_mb(
                16384, "paper", 0, available_ram_mb=3072
            ),
            1024,
        )

    def test_without_available_keeps_formula(self) -> None:
        self.assertEqual(
            server_optimize.recommend_server_memory_mb(16384, "paper", 120),
            3584,
        )


class PlanMemoryIntegrationTests(unittest.TestCase):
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

    def _plan(self, available: int, gpus=()):
        config = mock.Mock()
        config.memory_for.return_value = 4096
        config.jvm_args_for.return_value = ""
        config.game_path = self.root
        with (
            mock.patch(
                "darkitten.optimize.resolve_context",
                return_value=self.context,
            ),
            mock.patch(
                "darkitten.optimize.detect_gpus", return_value=list(gpus)
            ),
        ):
            return optimize.build_optimization_plan(
                self.context.version_id,
                config,
                [],
                total_ram_mb=16384,
                available_ram_mb=available,
            )

    def test_plan_exposes_available_and_tightens(self) -> None:
        plan = self._plan(6144)
        self.assertEqual(plan.available_ram_mb, 6144)
        self.assertLessEqual(plan.recommended_memory_mb, 2868)

    def test_plan_warns_on_low_available(self) -> None:
        plan = self._plan(3072)
        self.assertTrue(any("可用内存" in item for item in plan.warnings))
        self.assertEqual(plan.recommended_memory_mb, 1024)

    def test_plan_uses_oom_history(self) -> None:
        logs = self.root / "logs"
        logs.mkdir()
        (logs / "latest.log").write_text(
            "java.lang.OutOfMemoryError: Java heap space\n", encoding="utf-8"
        )
        plan = self._plan(0)
        self.assertEqual(plan.recommended_memory_mb, 3584)
        self.assertTrue(any("内存不足" in item for item in plan.warnings))

    def test_plan_warns_for_shared_gpu(self) -> None:
        gpu = optimize.GpuInfo(name="Intel(R) UHD Graphics 630", kind="intel")
        plan = self._plan(0, gpus=[gpu])
        self.assertTrue(any("核显" in item for item in plan.warnings))


if __name__ == "__main__":
    unittest.main()
