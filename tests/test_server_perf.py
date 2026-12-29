"""服务端性能汇总与日志指标解析的离线测试。"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import servers  # noqa: E402


class FakeProc:
    def __init__(self, lines, code=0) -> None:
        self.stdout = iter(lines)
        self.pid = 4321
        self._code = code

    def wait(self, timeout=None):
        return self._code

    def poll(self):
        return self._code


class FakeSampler:
    current_ram_mb = 777

    def __init__(self) -> None:
        self.stopped = False

    def summary(self) -> dict:
        return {
            "peak_ram_mb": 512,
            "avg_cpu_percent": 25.0,
            "window_seconds": 0.0,
            "samples": 10,
        }

    def stop(self, timeout: float = 3.0) -> dict:
        self.stopped = True
        return self.summary()


class ServerPerfTests(unittest.TestCase):
    def make_process(self) -> servers.ServerProcess:
        info = servers.ServerInfo(
            folder="perf-test",
            name="性能服",
            kind="paper",
            mc_version="1.21.1",
        )
        return servers.ServerProcess(info)

    def test_log_metrics_and_summary_are_recorded(self) -> None:
        process = self.make_process()
        process.process = FakeProc(
            [
                "[12:00:00] Starting minecraft server version 1.21.1",
                '[12:00:34] Done (34.567s)! For help, type "help"',
                "[12:05:00] [Server thread/WARN]: Can't keep up! "
                "Is the server overloaded? Running 5000ms or 100 ticks behind",
                "[12:06:00] Stopping server",
            ]
        )
        process._started_at = time.monotonic() - 120.0
        process.tps = 19.8
        process.mspt = 50.5
        sampler = FakeSampler()
        process._perf_sampler = sampler
        ready: list[bool] = []
        process.ready.connect(lambda: ready.append(True))
        output: list[str] = []
        process.output.connect(output.append)
        recorded: list[dict] = []

        def fake_record(key, **kwargs):
            recorded.append({"key": key, **kwargs})

        with mock.patch.object(
            servers.game_perf, "record_session", fake_record
        ):
            process._read_output(
                process.process,
                process._session,
                process._started_at,
                sampler,
                process._metrics_stop,
            )

        self.assertEqual(process.startup_seconds, 34.567)
        self.assertEqual(process.lag_events, 1)
        self.assertEqual(ready, [True])
        self.assertTrue(sampler.stopped)
        self.assertEqual(process.state, "stopped")
        self.assertEqual(len(recorded), 1)
        record = recorded[0]
        self.assertEqual(record["key"], "server:perf-test")
        self.assertEqual(record["exit_code"], 0)
        self.assertEqual(record["peak_ram_mb"], 512)
        self.assertAlmostEqual(record["avg_cpu_percent"], 25.0)
        self.assertEqual(record["startup_seconds"], 34.567)
        self.assertEqual(record["lag_events"], 1)
        self.assertEqual(record["tps"], 19.8)
        self.assertEqual(record["mspt"], 50.5)
        self.assertGreater(record["runtime"], 100)
        self.assertTrue(
            any(line.startswith("服务端性能：") for line in output)
        )

    def test_live_metrics_while_running(self) -> None:
        process = self.make_process()
        process.process = FakeProc([], code=None)
        process._started_at = time.monotonic() - 30.0
        process.startup_seconds = 12.5
        process.lag_events = 2
        process._perf_sampler = FakeSampler()

        metrics = process.live_metrics()

        self.assertEqual(metrics["current_ram_mb"], 777)
        self.assertEqual(metrics["peak_ram_mb"], 512)
        self.assertAlmostEqual(metrics["avg_cpu_percent"], 25.0)
        self.assertEqual(metrics["startup_seconds"], 12.5)
        self.assertEqual(metrics["lag_events"], 2)
        self.assertGreater(metrics["runtime"], 20.0)

    def test_done_regex_requires_bang(self) -> None:
        process = self.make_process()
        process.process = FakeProc(
            ["[12:00:00] Done (34.567s) but not really"]
        )
        process._started_at = time.monotonic()
        sampler = FakeSampler()
        process._perf_sampler = sampler
        with mock.patch.object(servers.game_perf, "record_session"):
            process._read_output(
                process.process,
                process._session,
                process._started_at,
                sampler,
                process._metrics_stop,
            )
        self.assertEqual(process.startup_seconds, 0.0)


if __name__ == "__main__":
    unittest.main()
