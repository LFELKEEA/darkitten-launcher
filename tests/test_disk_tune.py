"""磁盘吞吐自适应与空间估算的单元测试。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import disk_tune  # noqa: E402


class DiskSpaceTests(unittest.TestCase):
    def test_enough_space_includes_headroom(self) -> None:
        with mock.patch.object(disk_tune, "free_bytes", return_value=1000):
            report = disk_tune.check_space(
                "E:/tmp", 900, headroom=0.1, minimum_headroom=50
            )
        self.assertTrue(report.ok)
        self.assertEqual(report.required, 990)
        self.assertEqual(report.message, "")

    def test_insufficient_space_reports_numbers(self) -> None:
        with mock.patch.object(disk_tune, "free_bytes", return_value=1000):
            report = disk_tune.check_space(
                "E:/tmp", 950, headroom=0.1, minimum_headroom=50
            )
        self.assertFalse(report.ok)
        self.assertIn("磁盘空间不足", report.message)
        self.assertIn("1000 B", report.message)

    def test_unknown_free_space_does_not_block(self) -> None:
        with mock.patch.object(disk_tune, "free_bytes", return_value=None):
            report = disk_tune.check_space("E:/tmp", 10)
        self.assertTrue(report.ok)
        self.assertIsNone(report.free)

    def test_require_space_raises(self) -> None:
        with mock.patch.object(disk_tune, "free_bytes", return_value=1):
            with self.assertRaises(disk_tune.DiskSpaceError) as ctx:
                disk_tune.require_space("E:/tmp", 1024, label="导入整合包")
        self.assertIn("导入整合包失败", str(ctx.exception))

    def test_zero_need_is_always_ok(self) -> None:
        with mock.patch.object(disk_tune, "free_bytes", return_value=0):
            report = disk_tune.check_space("E:/tmp", 0)
        self.assertTrue(report.ok)
        self.assertEqual(report.required, 0)


class WorkerPlanTests(unittest.TestCase):
    def test_hash_workers_follow_measured_read_speed(self) -> None:
        cases = [
            (disk_tune.DiskProbe(20, 10), 1),
            (disk_tune.DiskProbe(40, 60), 2),
            (disk_tune.DiskProbe(80, 200), 4),
            (disk_tune.DiskProbe(300, 500), 6),
            (disk_tune.DiskProbe(800, 1500), 8),
        ]
        for probe, expected in cases:
            with self.subTest(probe=probe):
                count = disk_tune.plan_hash_workers(
                    "E:/tmp",
                    8,
                    files=40,
                    total_bytes=128 * 1024 * 1024,
                    probe_func=lambda _p, p=probe: p,
                )
                self.assertEqual(count, expected)

    def test_hash_workers_never_exceed_requested(self) -> None:
        count = disk_tune.plan_hash_workers(
            "E:/tmp",
            3,
            files=40,
            total_bytes=128 * 1024 * 1024,
            probe_func=lambda _p: disk_tune.DiskProbe(800, 1500),
        )
        self.assertEqual(count, 3)

    def test_small_batch_skips_probe(self) -> None:
        calls: list[Path] = []

        def probe(path: Path) -> disk_tune.DiskProbe:
            calls.append(path)
            return disk_tune.DiskProbe(1, 1)

        self.assertEqual(
            disk_tune.plan_hash_workers(
                "E:/tmp", 8, files=3, probe_func=probe
            ),
            4,
        )
        self.assertEqual(
            disk_tune.plan_hash_workers(
                "E:/tmp",
                8,
                files=40,
                total_bytes=1024 * 1024,
                probe_func=probe,
            ),
            4,
        )
        self.assertEqual(calls, [])

    def test_probe_failure_keeps_requested(self) -> None:
        def boom(_path: Path) -> disk_tune.DiskProbe:
            raise OSError("no disk")

        self.assertEqual(
            disk_tune.plan_hash_workers(
                "E:/tmp",
                6,
                files=40,
                total_bytes=128 * 1024 * 1024,
                probe_func=boom,
            ),
            6,
        )

    def test_meta_workers_cap_by_speed(self) -> None:
        cases = [
            (50, 2),
            (200, 4),
            (600, 6),
            (2000, 8),
        ]
        for speed, expected in cases:
            with self.subTest(speed=speed):
                count = disk_tune.plan_meta_workers(
                    "E:/tmp",
                    12,
                    files=200,
                    probe_func=lambda _p, s=speed: disk_tune.DiskProbe(s, s),
                )
                self.assertEqual(count, expected)

    def test_meta_workers_small_batch(self) -> None:
        self.assertEqual(
            disk_tune.plan_meta_workers("E:/tmp", 12, files=20), 4
        )


class ProbeTests(unittest.TestCase):
    def test_probe_measures_local_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = disk_tune.probe(tmp)
            self.assertIsInstance(result, disk_tune.DiskProbe)
            self.assertGreaterEqual(result.write_mbps, 0)
            self.assertGreaterEqual(result.read_mbps, 0)
            leftovers = list(Path(tmp).glob(".dkl-disk-probe-*"))
            self.assertEqual(leftovers, [])

    def test_describe_never_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            text = disk_tune.describe(tmp)
            self.assertIsInstance(text, str)
            self.assertTrue(text)


if __name__ == "__main__":
    unittest.main()
