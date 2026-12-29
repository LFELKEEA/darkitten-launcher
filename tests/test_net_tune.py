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
    with net_tune._state_lock:
        net_tune._outcomes.clear()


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
        self.assertEqual(net_tune.attempts(), 3)
        self.assertGreaterEqual(net_tune.timeout(), 15.0)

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

    def test_asset_workers_only_relaxes_fast(self) -> None:
        _reset("fast")
        self.assertEqual(net_tune.asset_workers(64), 48)
        self.assertEqual(net_tune.workers(64), 40)
        _reset("normal")
        self.assertEqual(net_tune.asset_workers(64), 32)
        _reset("weak")
        self.assertEqual(net_tune.asset_workers(64), 3)
        _reset("offline")
        self.assertEqual(net_tune.asset_workers(64), 1)


class AdaptTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset("fast")
        patcher = mock.patch.object(net_tune, "_save_disk")
        patcher.start()
        self.addCleanup(mock.patch.stopall)

    def test_single_file_candidates_do_not_degrade(self) -> None:
        # 一个文件的 3 条候选全部失败，只是 3 个样本，不足以降档。
        for _ in range(3):
            net_tune.note_failure()
        self.assertEqual(net_tune.current().level, "fast")

    def test_failure_window_degrades_one_step(self) -> None:
        # 8 个样本里 5 次失败（62.5%）才降一档。
        for _ in range(3):
            net_tune.note_success()
        for _ in range(5):
            net_tune.note_failure()
        self.assertEqual(net_tune.current().level, "normal")

    def test_failures_stop_at_weak(self) -> None:
        _reset("normal")
        for _ in range(8):
            net_tune.note_failure()
        self.assertEqual(net_tune.current().level, "weak")
        # 下载失败不能把档位压到 offline，offline 只由探测判定。
        for _ in range(16):
            net_tune.note_failure()
        self.assertEqual(net_tune.current().level, "weak")

    def test_successes_recover(self) -> None:
        _reset("weak")
        for _ in range(8):
            net_tune.note_success()
        self.assertEqual(net_tune.current().level, "normal")

    def test_mixed_results_do_not_degrade(self) -> None:
        _reset("fast")
        for _ in range(5):
            net_tune.note_success()
        for _ in range(3):
            net_tune.note_failure()
        self.assertEqual(net_tune.current().level, "fast")

    def test_success_after_offline_jumps_to_normal(self) -> None:
        _reset("offline")
        net_tune.note_success()
        self.assertEqual(net_tune.current().level, "normal")

    def test_failures_cannot_lift_offline_to_weak(self) -> None:
        # 降档路径的下限是 weak，但不能把已经是 offline 的档位反向上调。
        _reset("offline")
        for _ in range(16):
            net_tune.note_failure()
        self.assertEqual(net_tune.current().level, "offline")
        self.assertTrue(net_tune.prefer_cache())

    def test_auto_profile_uses_short_ttl(self) -> None:
        _reset("fast")
        for _ in range(8):
            net_tune.note_failure()
        profile = net_tune.current()
        self.assertTrue(profile.auto)
        self.assertEqual(net_tune._profile_ttl(profile), net_tune.AUTO_TTL)


if __name__ == "__main__":
    unittest.main()
