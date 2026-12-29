"""游戏会话性能统计（game_perf）的离线测试。"""

from __future__ import annotations

import json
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

from darkitten import game_perf  # noqa: E402


class FakeClock:
    """每次调用前进固定秒数，让采样线程的墙钟可控。"""

    def __init__(self, step: float = 1.0) -> None:
        self.value = 0.0
        self.step = float(step)

    def __call__(self) -> float:
        value = self.value
        self.value += self.step
        return value


class SamplerTests(unittest.TestCase):
    def test_collects_peak_ram_and_average_cpu(self) -> None:
        samples = iter(
            [
                (100 * 1024 * 1024, 10.0, 80 * 1024 * 1024),
                (300 * 1024 * 1024, 10.5, 200 * 1024 * 1024),
                (200 * 1024 * 1024, 11.0, 150 * 1024 * 1024),
                (250 * 1024 * 1024, 11.2, 220 * 1024 * 1024),
            ]
        )
        alive = iter([True, True, True, False])
        sampler = game_perf.SessionSampler(
            4321,
            interval=0.01,
            sample_fn=lambda _pid: next(samples, None),
            alive_fn=lambda _pid: next(alive, False),
            clock=FakeClock(1.0),
        )
        sampler.start()
        # stop() 会设置停止事件，给采样线程留几轮循环再收尾。
        time.sleep(0.15)
        summary = sampler.stop(timeout=2.0)
        self.assertEqual(summary["peak_ram_mb"], 300)
        self.assertEqual(summary["samples"], 4)
        self.assertAlmostEqual(summary["avg_cpu_percent"], 40.0, places=1)
        self.assertEqual(summary["window_seconds"], 0.0)
        self.assertEqual(sampler.current_ram_mb, 220)

    def test_window_probe_records_appearance_time(self) -> None:
        sampler = game_perf.SessionSampler(
            4321,
            interval=0.01,
            sample_fn=lambda _pid: None,
            alive_fn=lambda _pid: False,
            window_probe=lambda _pid: True,
            clock=FakeClock(1.0),
        )
        sampler.start()
        summary = sampler.stop(timeout=2.0)
        self.assertGreater(summary["window_seconds"], 0.0)
        self.assertEqual(summary["peak_ram_mb"], 0)
        self.assertEqual(summary["avg_cpu_percent"], 0.0)

    def test_missing_samples_still_exits(self) -> None:
        sampler = game_perf.SessionSampler(
            4321,
            interval=0.01,
            sample_fn=lambda _pid: None,
            alive_fn=lambda _pid: False,
            clock=FakeClock(1.0),
        )
        sampler.start()
        summary = sampler.stop(timeout=2.0)
        self.assertEqual(
            summary,
            {
                "peak_ram_mb": 0,
                "avg_cpu_percent": 0.0,
                "window_seconds": 0.0,
                "samples": 0,
            },
        )


class RecordTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "game_perf.json"
        patcher = mock.patch.object(game_perf, "STATE_PATH", self.state)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_record_and_stats(self) -> None:
        record = game_perf.record_session(
            "1.20.1",
            runtime=3600.0,
            exit_code=1,
            peak_ram_mb=3072,
            avg_cpu_percent=42.5,
            window_seconds=9.2,
            samples=1800,
        )
        self.assertIsNotNone(record)
        sessions = game_perf.recent_sessions("1.20.1")
        self.assertEqual(len(sessions), 1)
        stats = game_perf.session_stats("1.20.1")
        self.assertEqual(stats["count"], 1)
        self.assertAlmostEqual(stats["avg_runtime"], 3600.0)
        self.assertEqual(stats["avg_peak_ram_mb"], 3072.0)
        self.assertEqual(stats["max_peak_ram_mb"], 3072)
        self.assertAlmostEqual(stats["avg_cpu_percent"], 42.5)
        self.assertAlmostEqual(stats["avg_window_seconds"], 9.2)
        data = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertIn("1.20.1", data["instances"])

    def test_empty_version_is_ignored(self) -> None:
        self.assertIsNone(game_perf.record_session("", runtime=10))
        self.assertEqual(game_perf.recent_sessions(""), [])

    def test_sessions_are_capped(self) -> None:
        for index in range(game_perf.MAX_SESSIONS + 5):
            game_perf.record_session("v", runtime=float(index + 1))
        sessions = game_perf.recent_sessions("v", limit=0)
        self.assertEqual(len(sessions), game_perf.MAX_SESSIONS)
        self.assertEqual(sessions[-1]["runtime"], float(game_perf.MAX_SESSIONS + 5))

    def test_instances_are_capped(self) -> None:
        with mock.patch.object(game_perf, "MAX_INSTANCES", 2):
            for name in ("a", "b", "c"):
                game_perf.record_session(name, runtime=1.0)
        data = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(len(data["instances"]), 2)

    def test_stats_line_text(self) -> None:
        game_perf.record_session(
            "v", runtime=3600, peak_ram_mb=2048, avg_cpu_percent=40,
            window_seconds=8, samples=900,
        )
        game_perf.record_session(
            "v", runtime=1800, peak_ram_mb=3072, avg_cpu_percent=50,
            window_seconds=10, samples=900,
        )
        line = game_perf.stats_line("v")
        self.assertIn("最近 2 局", line)
        self.assertIn("平均峰值内存 2560 MB", line)
        self.assertIn("平均 CPU 45%", line)
        self.assertIn("窗口出现 9.0 秒", line)

    def test_stats_line_empty(self) -> None:
        self.assertEqual(game_perf.stats_line("missing"), "")

    def test_server_fields_in_stats_line(self) -> None:
        game_perf.record_session(
            "server:x",
            runtime=600,
            startup_seconds=12.3,
            lag_events=2,
            peak_ram_mb=1024,
            avg_cpu_percent=30,
            samples=100,
            tps=19.5,
            mspt=52.2,
        )
        record = game_perf.recent_sessions("server:x")[-1]
        self.assertEqual(record["startup_seconds"], 12.3)
        self.assertEqual(record["lag_events"], 2)
        self.assertEqual(record["tps"], 19.5)
        self.assertEqual(record["mspt"], 52.2)
        line = game_perf.stats_line("server:x")
        self.assertIn("平均启动 12.3 秒", line)
        self.assertIn("平均 TPS 19.5", line)
        self.assertIn("平均 MSPT 52.2 ms", line)
        self.assertIn("卡顿警告 2 次", line)

    def test_format_perf(self) -> None:
        text = game_perf.format_perf(
            {
                "runtime": 65,
                "startup_seconds": 9.94,
                "peak_ram_mb": 1024,
                "avg_cpu_percent": 50,
                "samples": 10,
                "lag_events": 1,
                "tps": 19.5,
                "mspt": 52.2,
            }
        )
        self.assertIn("运行 1m5s", text)
        self.assertIn("启动耗时 9.9 秒", text)
        self.assertIn("峰值内存 1024 MB", text)
        self.assertIn("TPS 19.5", text)
        self.assertIn("MSPT 52.2 ms", text)
        self.assertIn("卡顿警告 1 次", text)
        self.assertEqual(game_perf.format_perf({}), "")

    def test_malformed_state_is_tolerated(self) -> None:
        self.state.write_text("{not json", encoding="utf-8")
        self.assertEqual(game_perf.recent_sessions("v"), [])
        self.assertIsNotNone(game_perf.record_session("v", runtime=5))

    def test_reset(self) -> None:
        game_perf.record_session("a", runtime=1)
        game_perf.record_session("b", runtime=2)
        game_perf.reset("a")
        self.assertEqual(game_perf.recent_sessions("a"), [])
        self.assertEqual(len(game_perf.recent_sessions("b")), 1)
        game_perf.reset()
        self.assertEqual(game_perf.recent_sessions("b"), [])


class RealProcessTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "仅 Windows 有进程采样")
    def test_sample_current_process(self) -> None:
        result = game_perf.sample_process(os.getpid())
        self.assertIsNotNone(result)
        peak, cpu, current = result
        self.assertGreater(peak, 0)
        self.assertGreaterEqual(cpu, 0.0)
        self.assertGreater(current, 0)

    @unittest.skipUnless(sys.platform == "win32", "仅 Windows 有进程采样")
    def test_pid_alive(self) -> None:
        self.assertTrue(game_perf._pid_alive(os.getpid()))


if __name__ == "__main__":
    unittest.main()
