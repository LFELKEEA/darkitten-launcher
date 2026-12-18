"""弱网自适应（net_tune）的单元测试，全部离线运行。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import net_tune  # noqa: E402


def _reset(level: str | None = None) -> None:
    net_tune._profile = (
        net_tune.NetProfile(level=level, updated=0.0) if level else None
    )
    net_tune._profiled_at = 0.0
    net_tune._disk_loaded = True
    net_tune._consecutive_failures = 0
    net_tune._consecutive_successes = 0


class ProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset()
        self.save = mock.patch.object(net_tune, "_save_disk").start()
        self.addCleanup(mock.patch.stopall)

    def test_fast_network(self) -> None:
        def fake(url: str):
            return (True, 120) if "mojang" in url else (True, 300)

        with mock.patch.object(net_tune, "_probe", side_effect=fake):
            profile = net_tune.ensure_profile(force=True)
        self.assertEqual(profile.level, "fast")
        self.assertEqual(profile.latency_ms, 120)

    def test_slow_network_is_weak(self) -> None:
        with mock.patch.object(net_tune, "_probe", return_value=(True, 2400)):
            profile = net_tune.ensure_profile(force=True)
        self.assertEqual(profile.level, "weak")

    def test_official_down_prefers_mirror(self) -> None:
        def fake(url: str):
            return (False, 0) if "piston-meta" in url else (True, 800)

        with mock.patch.object(net_tune, "_probe", side_effect=fake):
            profile = net_tune.ensure_profile(force=True)
        self.assertEqual(profile.level, "normal")
        self.assertIn("镜像", profile.reason)

    def test_offline(self) -> None:
        with mock.patch.object(net_tune, "_probe", return_value=(False, 0)):
            profile = net_tune.ensure_profile(force=True)
        self.assertEqual(profile.level, "offline")
        self.assertTrue(net_tune.prefer_cache())

    def test_cached_profile_avoids_probe(self) -> None:
        with mock.patch.object(net_tune, "_probe", return_value=(True, 200)):
            first = net_tune.ensure_profile(force=True)
        with mock.patch.object(
            net_tune, "_probe", side_effect=AssertionError("不应重复测速")
        ):
            second = net_tune.ensure_profile()
        self.assertIs(first, second)


class TuningTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset()

    def tearDown(self) -> None:
        _reset()

    def test_limits_by_level(self) -> None:
        _reset("fast")
        self.assertEqual(net_tune.connections(8), 8)
        self.assertEqual(net_tune.connections(64), 64)
        self.assertEqual(net_tune.workers(8), 8)
        self.assertEqual(net_tune.attempts(), 3)

        _reset("normal")
        self.assertEqual(net_tune.connections(8), 8)
        # 用户在设置里选了 64 线程，一般网络也要照办，不能偷偷砍到 12。
        self.assertEqual(net_tune.connections(32), 32)
        self.assertEqual(net_tune.connections(64), 64)
        self.assertEqual(net_tune.workers(8), 8)

        _reset("weak")
        self.assertEqual(net_tune.connections(8), 2)
        self.assertEqual(net_tune.connections(64), 2)
        self.assertEqual(net_tune.workers(8), 3)
        self.assertEqual(net_tune.attempts(), 5)
        self.assertGreaterEqual(net_tune.timeout(), 20.0)

        _reset("offline")
        self.assertEqual(net_tune.connections(8), 1)
        self.assertTrue(net_tune.prefer_cache())

    def test_small_default_is_not_raised(self) -> None:
        _reset("fast")
        self.assertEqual(net_tune.connections(1), 1)
        # 用户设置里给了 16 线程时，良好网络下不应再被砍到 8 以下。
        self.assertEqual(net_tune.workers(16), 16)
        self.assertEqual(net_tune.workers(64), 40)
        _reset("normal")
        self.assertEqual(net_tune.workers(16), 16)
        self.assertEqual(net_tune.workers(64), 32)


class AdaptTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset("fast")
        patcher = mock.patch.object(net_tune, "_save_disk")
        patcher.start()
        self.addCleanup(mock.patch.stopall)

    def test_three_failures_degrade_one_step(self) -> None:
        for _ in range(3):
            net_tune.note_failure()
        self.assertEqual(net_tune.current().level, "normal")
        for _ in range(3):
            net_tune.note_failure()
        self.assertEqual(net_tune.current().level, "weak")

    def test_failures_stop_at_offline(self) -> None:
        _reset("offline")
        for _ in range(9):
            net_tune.note_failure()
        self.assertEqual(net_tune.current().level, "offline")

    def test_successes_recover(self) -> None:
        _reset("weak")
        for _ in range(6):
            net_tune.note_success()
        self.assertEqual(net_tune.current().level, "normal")

    def test_failure_resets_success_streak(self) -> None:
        _reset("weak")
        for _ in range(5):
            net_tune.note_success()
        net_tune.note_failure()
        for _ in range(5):
            net_tune.note_success()
        self.assertEqual(net_tune.current().level, "weak")

    def test_success_after_offline_jumps_to_normal(self) -> None:
        _reset("offline")
        net_tune.note_success()
        self.assertEqual(net_tune.current().level, "normal")


if __name__ == "__main__":
    unittest.main()
