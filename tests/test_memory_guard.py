"""手动内存设置与内存不足自动上调的回归测试，全部离线运行。"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import game_guard  # noqa: E402


class StubConfig:
    """只实现内存相关方法的最小配置对象。"""

    def __init__(
        self,
        memory_mb: int = 4096,
        version_memory: dict[str, int] | None = None,
        jvm_args: str = "",
        version_jvm_args: dict[str, str] | None = None,
    ) -> None:
        self.memory_mb = int(memory_mb)
        self.version_memory = dict(version_memory or {})
        self.jvm_args = jvm_args
        self.version_jvm_args = dict(version_jvm_args or {})

    def memory_for(self, version_id: str) -> int:
        value = int(self.version_memory.get(str(version_id), 0) or 0)
        return value if value >= 512 else self.memory_mb

    def jvm_args_for(self, version_id: str) -> str:
        key = str(version_id)
        if key in self.version_jvm_args:
            return str(self.version_jvm_args[key])
        return str(self.jvm_args)

    def save(self) -> None:
        pass


class MemoryLimitTests(unittest.TestCase):
    def test_limits_leave_room_for_system(self) -> None:
        self.assertEqual(game_guard.memory_limits(16384), (512, 14336))
        self.assertEqual(game_guard.memory_limits(4096), (512, 4096))
        self.assertEqual(game_guard.memory_limits(0), (512, 14336))


class JvmXmxTests(unittest.TestCase):
    def test_reads_common_forms(self) -> None:
        self.assertEqual(game_guard.jvm_xmx_mb("-Xmx6G"), 6144)
        self.assertEqual(game_guard.jvm_xmx_mb("-Xmx 5120M"), 5120)
        self.assertEqual(game_guard.jvm_xmx_mb("-Xmx8192 -XX:+UseG1GC"), 8192)
        self.assertIsNone(game_guard.jvm_xmx_mb("-XX:+UseG1GC"))

    def test_broken_quotes_are_ignored(self) -> None:
        self.assertIsNone(game_guard.jvm_xmx_mb('-Dfoo="unterminated'))


class SetVersionMemoryTests(unittest.TestCase):
    def test_sets_version_override(self) -> None:
        config = StubConfig(memory_mb=4096)
        value = game_guard.set_version_memory(config, "v1", 6144)
        self.assertEqual(value, 6144)
        self.assertEqual(config.version_memory["v1"], 6144)
        self.assertEqual(config.memory_for("v1"), 6144)
        self.assertEqual(config.memory_for("v2"), 4096)

    def test_follow_global_removes_override(self) -> None:
        config = StubConfig(memory_mb=4096, version_memory={"v1": 6144})
        value = game_guard.set_version_memory(config, "v1", None)
        self.assertEqual(value, 4096)
        self.assertNotIn("v1", config.version_memory)
        self.assertEqual(config.memory_for("v1"), 4096)

    def test_rewrites_global_xmx_per_version(self) -> None:
        config = StubConfig(memory_mb=4096, jvm_args="-Xmx8G -XX:+UseG1GC")
        game_guard.set_version_memory(config, "v1", 6144)
        self.assertEqual(config.jvm_args, "-Xmx8G -XX:+UseG1GC")
        self.assertEqual(
            game_guard.jvm_xmx_mb(config.version_jvm_args["v1"]), 6144
        )
        self.assertEqual(
            game_guard.jvm_xmx_mb(config.jvm_args_for("v2")), 8192
        )

    def test_follow_global_strips_version_xmx(self) -> None:
        config = StubConfig(
            memory_mb=4096,
            version_memory={"v1": 6144},
            version_jvm_args={"v1": "-Xmx6144M"},
        )
        game_guard.set_version_memory(config, "v1", None)
        self.assertNotIn("v1", config.version_memory)
        self.assertNotIn("v1", config.version_jvm_args)
        self.assertEqual(config.jvm_args_for("v1"), "")

    def test_follow_global_keeps_other_args(self) -> None:
        config = StubConfig(
            memory_mb=4096,
            version_memory={"v1": 6144},
            version_jvm_args={"v1": "-Xmx6144M -XX:+UseG1GC"},
        )
        game_guard.set_version_memory(config, "v1", None)
        self.assertEqual(config.version_jvm_args["v1"], "-XX:+UseG1GC")
        self.assertIsNone(game_guard.jvm_xmx_mb(config.jvm_args_for("v1")))


class AutoIncreaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.log = root / "game-guard.log"
        patcher = mock.patch.object(game_guard, "LOG_PATH", self.log)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_bumps_one_step(self) -> None:
        config = StubConfig(memory_mb=4096)
        bump = game_guard.auto_increase_memory(
            config, "v1", total_mb=16384, available_mb=12288
        )
        self.assertTrue(bump.applied)
        self.assertEqual((bump.old_mb, bump.new_mb), (4096, 5120))
        self.assertEqual(config.version_memory["v1"], 5120)
        self.assertIn("下次启动生效", bump.summary())

    def test_keeps_other_versions_unchanged(self) -> None:
        config = StubConfig(memory_mb=4096, version_memory={"v2": 8192})
        game_guard.auto_increase_memory(
            config, "v1", total_mb=16384, available_mb=12288
        )
        self.assertEqual(config.memory_for("v2"), 8192)

    def test_respects_upper_limit(self) -> None:
        config = StubConfig(memory_mb=15872)
        bump = game_guard.auto_increase_memory(
            config, "v1", total_mb=32768, available_mb=24576
        )
        self.assertTrue(bump.applied)
        self.assertEqual(bump.new_mb, game_guard.OOM_MAX_MB)

        config = StubConfig(memory_mb=game_guard.OOM_MAX_MB)
        bump = game_guard.auto_increase_memory(
            config, "v1", total_mb=32768, available_mb=24576
        )
        self.assertFalse(bump.applied)
        self.assertIn("上限", bump.note)

    def test_stops_when_machine_is_full(self) -> None:
        config = StubConfig(memory_mb=4096)
        bump = game_guard.auto_increase_memory(
            config, "v1", total_mb=8192, available_mb=3072
        )
        self.assertFalse(bump.applied)
        self.assertIn("本机可用内存", bump.note)
        self.assertNotIn("v1", config.version_memory)

    def test_rewrites_jvm_override(self) -> None:
        config = StubConfig(memory_mb=4096, jvm_args="-Xmx8G -XX:+UseG1GC")
        bump = game_guard.auto_increase_memory(
            config, "v1", total_mb=16384, available_mb=14336
        )
        self.assertTrue(bump.applied)
        self.assertEqual((bump.old_mb, bump.new_mb), (8192, 9216))
        self.assertEqual(
            game_guard.jvm_xmx_mb(config.version_jvm_args["v1"]), 9216
        )
        self.assertEqual(config.jvm_args, "-Xmx8G -XX:+UseG1GC")


class OomDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _write(self, relative: str, text: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_session_log_detected(self) -> None:
        path = self._write(
            "session.log", "java.lang.OutOfMemoryError: Java heap space\n"
        )
        self.assertTrue(
            game_guard.out_of_memory_after_crash(session_log=path)
        )

    def test_clean_session_log(self) -> None:
        path = self._write("session.log", "Done (12.3s)!\n")
        self.assertFalse(
            game_guard.out_of_memory_after_crash(session_log=path)
        )

    def test_latest_log_and_crash_report(self) -> None:
        self._write("logs/latest.log", "Java heap space\n")
        self.assertTrue(
            game_guard.out_of_memory_after_crash(game_dir=self.root)
        )

    def test_stale_log_is_ignored(self) -> None:
        path = self._write(
            "logs/latest.log", "java.lang.OutOfMemoryError\n"
        )
        old = time.time() - 3600
        os.utime(path, (old, old))
        self.assertFalse(
            game_guard.out_of_memory_after_crash(
                game_dir=self.root, since=time.time()
            )
        )

    def test_stale_crash_report_is_ignored(self) -> None:
        path = self._write(
            "crash-reports/crash-old.txt", "java.lang.OutOfMemoryError\n"
        )
        old = time.time() - 3600
        os.utime(path, (old, old))
        self.assertFalse(
            game_guard.out_of_memory_after_crash(
                game_dir=self.root, since=time.time()
            )
        )


if __name__ == "__main__":
    unittest.main()
