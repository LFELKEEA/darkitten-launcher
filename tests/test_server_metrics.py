"""服务端 TPS/MSPT 命令解析与采集状态测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import game_perf, servers  # noqa: E402


class ParseMetricsTests(unittest.TestCase):
    def test_tick_query_output(self) -> None:
        parsed = servers.parse_server_metrics(
            "Target tick rate: 20.0 per second. "
            "Average time per tick: 50.0 ms (maximum: 120.0 ms)"
        )
        self.assertEqual(parsed["tps"], 20.0)
        self.assertEqual(parsed["mspt"], 50.0)
        self.assertEqual(parsed["source"], "tick query")

    def test_tick_query_below_target(self) -> None:
        parsed = servers.parse_server_metrics(
            "Target tick rate: 20.0 per second. "
            "Average time per tick: 100.0 ms"
        )
        self.assertEqual(parsed["tps"], 10.0)
        self.assertEqual(parsed["mspt"], 100.0)

    def test_forge_output(self) -> None:
        parsed = servers.parse_server_metrics(
            "[Server thread/INFO]: Dim minecraft:overworld "
            "(minecraft:overworld): Mean tick time: 12.345 ms. "
            "Mean TPS: 18.500"
        )
        self.assertEqual(parsed["tps"], 18.5)
        self.assertEqual(parsed["mspt"], 12.35)
        self.assertEqual(parsed["source"], "forge tps")

    def test_paper_tps_output_with_color_codes(self) -> None:
        parsed = servers.parse_server_metrics(
            "§6TPS from last 1m, 5m, 15m: §a19.5, §a20.0, §a20.0"
        )
        self.assertEqual(parsed["tps"], 19.5)
        self.assertEqual(parsed["mspt"], 0.0)
        self.assertEqual(parsed["source"], "tps")

    def test_split_tick_target_and_average(self) -> None:
        parsed = servers.parse_server_metrics(
            "Average time per tick: 100.0 ms", target_tps=10.0
        )
        self.assertEqual(parsed["tps"], 10.0)
        self.assertEqual(parsed["mspt"], 100.0)
        self.assertFalse(parsed.get("estimated"))

    def test_missing_target_is_marked_as_estimate(self) -> None:
        parsed = servers.parse_server_metrics(
            "Average time per tick: 100.0 ms"
        )
        self.assertEqual(parsed["tps"], 10.0)
        self.assertTrue(parsed.get("estimated"))

    def test_unrelated_line_is_ignored(self) -> None:
        self.assertEqual(servers.parse_server_metrics("Done (3.2s)!"), {})
        self.assertEqual(servers.parse_server_metrics(""), {})


class CommandSelectionTests(unittest.TestCase):
    def test_paper_uses_tick_query_from_1_20_3(self) -> None:
        self.assertEqual(
            servers.server_metric_command("paper", "1.20.2"), "tps"
        )
        self.assertEqual(
            servers.server_metric_command("paper", "1.20.3"), "tick query"
        )
        self.assertEqual(
            servers.server_metric_command("paper", "1.21.11"), "tick query"
        )

    def test_server_types(self) -> None:
        self.assertEqual(
            servers.server_metric_command("spigot", "1.19.4"), "tps"
        )
        self.assertEqual(
            servers.server_metric_command("forge", "1.20.1"), "forge tps"
        )
        self.assertEqual(
            servers.server_metric_command("neoforge", "1.21.1"),
            "neoforge tps",
        )
        self.assertEqual(
            servers.server_metric_command("fabric", "1.21.1"), "tick query"
        )
        self.assertEqual(servers.server_metric_command("fabric", "1.19.2"), "")


class ProcessMetricsTests(unittest.TestCase):
    def make_process(self, kind: str = "paper", version: str = "1.21.1"):
        info = servers.ServerInfo(
            folder="metrics-test",
            name="指标服",
            kind=kind,
            mc_version=version,
        )
        return servers.ServerProcess(info)

    def test_automatic_query_response_is_consumed(self) -> None:
        process = self.make_process()
        process._metric_pending_at = time.monotonic()
        consumed = process._consume_metric_line(
            "TPS from last 1m, 5m, 15m: 19.5, 20.0, 20.0"
        )
        self.assertTrue(consumed)
        self.assertEqual(process.tps, 19.5)
        self.assertEqual(process._metric_pending_at, 0.0)

    def test_manual_command_output_still_shows(self) -> None:
        process = self.make_process()
        now = time.monotonic()
        with mock.patch.object(servers.time, "monotonic", return_value=now):
            consumed = process._consume_metric_line(
                "Target tick rate: 20.0 per second. "
                "Average time per tick: 25.0 ms"
            )
        self.assertFalse(consumed)
        self.assertEqual(process.tps, 20.0)
        self.assertEqual(process.mspt, 25.0)
        self.assertEqual(process._metrics_last_ok, now)

    def test_split_line_output_uses_first_line_target(self) -> None:
        process = self.make_process()
        process._metric_pending_at = time.monotonic()
        self.assertTrue(
            process._consume_metric_line(
                "Target tick rate: 10.0 per second."
            )
        )
        self.assertTrue(
            process._consume_metric_line(
                "Average time per tick: 50.0 ms"
            )
        )
        self.assertEqual(process.tps, 10.0)
        self.assertEqual(process.mspt, 50.0)
        self.assertFalse(process.metrics_estimated)

    def test_missing_target_marks_tps_as_estimated(self) -> None:
        process = self.make_process()
        process._metric_pending_at = time.monotonic()
        self.assertTrue(
            process._consume_metric_line(
                "Average time per tick: 100.0 ms"
            )
        )
        self.assertEqual(process.tps, 10.0)
        self.assertTrue(process.metrics_estimated)
        self.assertIn("估算", process.metrics_note)

    def test_unknown_command_disables_probe(self) -> None:
        process = self.make_process()
        process._metrics_supported = True
        process._metric_pending_at = time.monotonic()
        consumed = process._consume_metric_line(
            "Unknown command. Type \"/help\" for help."
        )
        self.assertTrue(consumed)
        self.assertFalse(process._metrics_supported)
        self.assertIn("不支持自动", process.metrics_note)

    def test_live_metrics_exposes_tps_and_mspt(self) -> None:
        process = self.make_process()
        process.tps = 19.8
        process.mspt = 50.5
        process._metrics_last_ok = time.monotonic()
        metrics = process.live_metrics()
        self.assertEqual(metrics["tps"], 19.8)
        self.assertEqual(metrics["mspt"], 50.5)
        self.assertFalse(metrics["metrics_stale"])

    def test_stale_metrics_are_hidden(self) -> None:
        process = self.make_process()
        process.tps = 19.8
        process.mspt = 50.5
        process._metrics_last_ok = (
            time.monotonic() - servers._METRICS_STALE_SECONDS - 1
        )
        metrics = process.live_metrics()
        self.assertEqual(metrics["tps"], 0.0)
        self.assertEqual(metrics["mspt"], 0.0)
        self.assertTrue(metrics["metrics_stale"])
        self.assertIn("已过期", metrics["metrics_note"])

    def test_stale_output_thread_does_not_clear_new_session(self) -> None:
        class FakeProc:
            stdout = iter(())

            def wait(self, timeout=None):
                return 0

        process = self.make_process()
        process._session = 2
        process.state = "running"
        new_proc = object()
        process.process = new_proc
        new_sampler = mock.Mock()
        process._perf_sampler = new_sampler
        old_sampler = mock.Mock()
        old_sampler.stop.return_value = {}
        old_stop = threading.Event()

        process._read_output(FakeProc(), 1, 0.0, old_sampler, old_stop)

        old_sampler.stop.assert_called_once()
        self.assertTrue(old_stop.is_set())
        self.assertIs(process.process, new_proc)
        self.assertEqual(process.state, "running")
        self.assertIs(process._perf_sampler, new_sampler)

    def test_stale_force_timer_does_not_kill_new_process(self) -> None:
        process = self.make_process()
        process._session = 2
        proc = mock.Mock()
        proc.poll.return_value = None
        process.process = proc
        process._force_stop(1)
        proc.terminate.assert_not_called()
        proc.kill.assert_not_called()


class GamePerfServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "game_perf.json"
        patcher = mock.patch.object(game_perf, "STATE_PATH", self.state)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_server_session_stores_and_summarizes_tps(self) -> None:
        game_perf.record_session(
            "server:x",
            runtime=600,
            startup_seconds=12.0,
            tps=19.5,
            mspt=52.2,
            samples=100,
        )
        record = game_perf.recent_sessions("server:x")[-1]
        self.assertEqual(record["tps"], 19.5)
        self.assertEqual(record["mspt"], 52.2)
        stats = game_perf.session_stats("server:x")
        self.assertEqual(stats["avg_tps"], 19.5)
        self.assertAlmostEqual(stats["avg_mspt"], 52.2)
        text = game_perf.format_perf(record)
        self.assertIn("TPS 19.5", text)
        self.assertIn("MSPT 52.2 ms", text)
        line = game_perf.stats_line("server:x")
        self.assertIn("平均 TPS 19.5", line)
        self.assertIn("平均 MSPT 52.2 ms", line)

    def test_comparison_includes_server_tps_and_mspt(self) -> None:
        with mock.patch.object(game_perf.time, "time", return_value=100):
            game_perf.record_session(
                "server:x", runtime=600, tps=19.0, mspt=60.0
            )
        with mock.patch.object(game_perf.time, "time", return_value=200):
            game_perf.note_optimization("server:x")
        with mock.patch.object(game_perf.time, "time", return_value=300):
            game_perf.record_session(
                "server:x", runtime=600, tps=20.0, mspt=45.0
            )
        data = game_perf.comparison("server:x")
        rows = {row["key"]: row for row in data["rows"]}
        self.assertTrue(rows["server_tps"]["available"])
        self.assertEqual(rows["server_tps"]["before"], 19.0)
        self.assertEqual(rows["server_tps"]["after"], 20.0)
        self.assertTrue(rows["server_mspt"]["available"])
        self.assertEqual(rows["server_mspt"]["before"], 60.0)
        self.assertEqual(rows["server_mspt"]["after"], 45.0)
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertIn("server:x", state["instances"])


if __name__ == "__main__":
    unittest.main()
