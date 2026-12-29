"""优化前后性能对比分组测试。"""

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

from darkitten import game_perf  # noqa: E402


class ComparisonTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.path = Path(self._temp.name) / "game_perf.json"
        self._patcher = mock.patch.object(game_perf, "STATE_PATH", self.path)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)
        self.addCleanup(self._temp.cleanup)

    def _session(self, at: float, **kwargs) -> None:
        with mock.patch.object(game_perf.time, "time", return_value=at):
            game_perf.record_session("1.21.11-fabric", **kwargs)

    def test_no_marker_is_unavailable(self) -> None:
        self._session(
            100,
            runtime=60,
            startup_seconds=10,
            peak_ram_mb=2048,
            samples=10,
        )
        data = game_perf.comparison("1.21.11-fabric")
        self.assertFalse(data["available"])
        self.assertIn("还没有应用过一键优化", data["reason"])

    def test_compares_sessions_before_and_after_mark(self) -> None:
        self._session(
            100,
            runtime=60,
            startup_seconds=10,
            peak_ram_mb=2048,
            avg_cpu_percent=40,
            samples=10,
            lag_events=3,
        )
        self._session(
            120,
            runtime=60,
            startup_seconds=12,
            peak_ram_mb=2200,
            avg_cpu_percent=50,
            samples=10,
            lag_events=1,
        )
        with mock.patch.object(game_perf.time, "time", return_value=200):
            game_perf.note_optimization(
                "1.21.11-fabric", kind="performance", summary="内存 4 GB"
            )
        self._session(
            300,
            runtime=60,
            startup_seconds=8,
            peak_ram_mb=1800,
            avg_cpu_percent=35,
            samples=10,
            lag_events=0,
        )
        data = game_perf.comparison("1.21.11-fabric")
        self.assertTrue(data["available"])
        self.assertEqual(data["before_count"], 2)
        self.assertEqual(data["after_count"], 1)
        rows = {row["key"]: row for row in data["rows"]}
        self.assertAlmostEqual(rows["startup_seconds"]["before"], 11.0)
        self.assertAlmostEqual(rows["startup_seconds"]["after"], 8.0)
        self.assertAlmostEqual(rows["peak_ram_mb"]["before"], 2124.0)
        self.assertEqual(rows["peak_ram_mb"]["after"], 1800)
        self.assertFalse(rows["fps"]["available"])
        self.assertIn("不可用", rows["fps"]["reason"])

    def test_mark_without_after_sessions_explains(self) -> None:
        self._session(100, runtime=60, startup_seconds=10, samples=4)
        with mock.patch.object(game_perf.time, "time", return_value=200):
            game_perf.note_optimization("1.21.11-fabric")
        data = game_perf.comparison("1.21.11-fabric")
        self.assertFalse(data["available"])
        self.assertIn("优化后还没有新的游戏会话", data["reason"])

    def test_marks_and_sessions_share_state(self) -> None:
        self._session(100, runtime=60, startup_seconds=10, samples=4)
        with mock.patch.object(game_perf.time, "time", return_value=200):
            game_perf.note_optimization("1.21.11-fabric")
        state = json.loads(self.path.read_text(encoding="utf-8"))
        entry = state["instances"]["1.21.11-fabric"]
        self.assertEqual(len(entry["sessions"]), 1)
        self.assertEqual(len(entry["marks"]), 1)
        self.assertEqual(game_perf.last_optimization("1.21.11-fabric")["at"], 200)


if __name__ == "__main__":
    unittest.main()
