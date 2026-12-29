"""游戏运行守护（game_guard）的单元测试，全部离线运行。"""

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

from darkitten import game_guard  # noqa: E402
from darkitten.mod_conflicts import ModDescriptor  # noqa: E402


class CrashStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.state = root / "game-crash-state.json"
        self.log = root / "game-guard.log"
        for name, value in (
            ("STATE_PATH", self.state),
            ("LOG_PATH", self.log),
        ):
            patcher = mock.patch.object(game_guard, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_count_grows_and_clears(self) -> None:
        self.assertEqual(game_guard.crash_count("1.20.1"), 0)
        self.assertEqual(game_guard.record_crash("1.20.1", 1, 10.0), 1)
        self.assertEqual(game_guard.record_crash("1.20.1", 1, 12.0), 2)
        self.assertTrue(game_guard.should_use_safe_mode("1.20.1"))
        game_guard.clear_crashes("1.20.1")
        self.assertEqual(game_guard.crash_count("1.20.1"), 0)
        self.assertFalse(game_guard.should_use_safe_mode("1.20.1"))

    def test_long_session_resets_streak(self) -> None:
        game_guard.record_crash("v", 1, 10.0)
        count = game_guard.record_crash(
            "v", 1, game_guard.STABLE_RUN_SECONDS + 1
        )
        self.assertEqual(count, 1)

    def test_versions_are_independent(self) -> None:
        game_guard.record_crash("a", 1, 5.0)
        game_guard.record_crash("a", 1, 5.0)
        self.assertEqual(game_guard.crash_count("b"), 0)
        self.assertEqual(game_guard.crash_count("a"), 2)

    def test_state_is_json(self) -> None:
        game_guard.record_crash("v", -1073741819, 1.0)
        data = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(data["v"]["count"], 1)
        self.assertEqual(data["v"]["exit_code"], -1073741819)


class MemoryTests(unittest.TestCase):
    def test_within_limit_is_untouched(self) -> None:
        value, note = game_guard.clamp_memory(
            8192, total_mb=16384, available_mb=32768
        )
        self.assertEqual(value, 8192)
        self.assertEqual(note, "")

    def test_oversized_is_clamped(self) -> None:
        value, note = game_guard.clamp_memory(
            16384, total_mb=8192, available_mb=16384
        )
        self.assertLess(value, 16384)
        self.assertGreaterEqual(value, 2048)
        self.assertEqual(value % 512, 0)
        self.assertIn("自动调整", note)

    def test_low_available_memory_tightens_ceiling(self) -> None:
        value, note = game_guard.clamp_memory(
            8192, total_mb=16384, available_mb=6144
        )
        self.assertEqual(value, 4608)
        self.assertIn("自动调整", note)

    def test_detection_failure_keeps_request(self) -> None:
        with mock.patch(
            "darkitten.optimize.system_memory_mb", return_value=0
        ), mock.patch(
            "darkitten.optimize.available_memory_mb", return_value=0
        ):
            value, note = game_guard.clamp_memory(6144)
        self.assertEqual(value, 6144)
        self.assertEqual(note, "")

    def test_zero_available_memory_clamps_to_minimum(self) -> None:
        value, note = game_guard.clamp_memory(
            8192, total_mb=16384, available_mb=0
        )
        self.assertEqual(value, 512)
        self.assertIn("自动调整", note)

    def test_available_below_reserve_does_not_exceed_it(self) -> None:
        value, _note = game_guard.clamp_memory(
            8192, total_mb=16384, available_mb=512
        )
        self.assertEqual(value, 512)

    def test_explicit_zero_total_is_not_treated_as_unknown(self) -> None:
        value, note = game_guard.clamp_memory(
            6144, total_mb=0, available_mb=0
        )
        self.assertEqual(value, 512)
        self.assertIn("自动调整", note)


class DiskWarningTests(unittest.TestCase):
    def test_low_space(self) -> None:
        usage = mock.Mock()
        usage.free = 300 * 1024 * 1024
        with mock.patch.object(game_guard.shutil, "disk_usage", return_value=usage):
            self.assertIn("只剩", game_guard.disk_warning(Path(".")))

    def test_enough_space(self) -> None:
        usage = mock.Mock()
        usage.free = 20 * 1024 * 1024 * 1024
        with mock.patch.object(game_guard.shutil, "disk_usage", return_value=usage):
            self.assertEqual(game_guard.disk_warning(Path(".")), "")

    def test_missing_path_is_silent(self) -> None:
        self.assertEqual(game_guard.disk_warning(Path("Z:/no/such/dir")), "")

    def test_full_disk_still_warns(self) -> None:
        usage = mock.Mock()
        usage.free = 0
        with mock.patch.object(
            game_guard.shutil, "disk_usage", return_value=usage
        ):
            self.assertIn("只剩 0 MB", game_guard.disk_warning(Path(".")))


def _descriptor(path: Path, version: str, modid: str = "sample") -> ModDescriptor:
    return ModDescriptor(
        path=path,
        name=path.stem,
        modids=[modid],
        version=version,
        loader="Fabric",
        loaders=["Fabric"],
    )


class AutoRepairTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.mods = self.root / "mods"
        self.mods.mkdir()
        patcher = mock.patch.object(
            game_guard, "LOG_PATH", self.root / "game-guard.log"
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_duplicate_modid_keeps_newest(self) -> None:
        old = self.mods / "sample-1.0.jar"
        new = self.mods / "sample-2.0.jar"
        old.write_bytes(b"old")
        new.write_bytes(b"new")
        descriptors = [
            _descriptor(old, "1.0"),
            _descriptor(new, "2.0"),
        ]

        result = game_guard.auto_repair(self.mods, descriptors, "fabric")

        self.assertTrue(result.changed)
        self.assertEqual(result.files, ["sample-1.0.jar"])
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertTrue(Path(result.backup_dir).is_dir())
        self.assertTrue(
            list(Path(result.backup_dir).glob("*.json")),
            "备份目录应写入清单",
        )

    def test_nothing_to_do(self) -> None:
        good = self.mods / "ok.jar"
        good.write_bytes(b"jar")
        result = game_guard.auto_repair(
            self.mods, [_descriptor(good, "1.0", "only")], "fabric"
        )
        self.assertFalse(result.changed)
        self.assertEqual(result.error, "")

    def test_loader_mismatch_is_removed(self) -> None:
        bad = self.mods / "forge-only.jar"
        bad.write_bytes(b"jar")
        desc = _descriptor(bad, "1.0", "forge_mod")
        desc.loader = "Forge"
        desc.loaders = ["Forge"]

        result = game_guard.auto_repair(self.mods, [desc], "fabric")

        self.assertTrue(result.changed)
        self.assertFalse(bad.exists())

    def test_empty_descriptors(self) -> None:
        result = game_guard.auto_repair(self.mods, [], "fabric")
        self.assertFalse(result.changed)
        self.assertEqual(result.summary(), "")


if __name__ == "__main__":
    unittest.main()
