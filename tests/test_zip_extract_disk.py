"""解压线程数的磁盘感知回归测试（只做计划，不真的解压）。"""

from __future__ import annotations

import sys
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.zip_extract import ExtractJob, plan_extract_threads  # noqa: E402


def make_jobs(count: int, size: int) -> list[ExtractJob]:
    jobs: list[ExtractJob] = []
    for index in range(count):
        info = zipfile.ZipInfo(f"mods/file-{index}.jar")
        info.file_size = size
        info.compress_size = size
        jobs.append(ExtractJob(info, Path("C:/tmp/dkl-extract") / f"file-{index}.jar"))
    return jobs


class PlanExtractThreadsTests(unittest.TestCase):
    def test_slow_disk_drops_concurrency(self) -> None:
        jobs = make_jobs(40, 1024 * 1024)
        self.assertEqual(plan_extract_threads(jobs, 4, probe=lambda _p: 10.0), 2)
        self.assertEqual(plan_extract_threads(jobs, 4, probe=lambda _p: 5.0), 1)

    def test_mechanical_and_fast_disk_caps(self) -> None:
        jobs = make_jobs(40, 1024 * 1024)
        self.assertEqual(plan_extract_threads(jobs, 8, probe=lambda _p: 40.0), 3)
        self.assertEqual(plan_extract_threads(jobs, 8, probe=lambda _p: 100.0), 4)
        self.assertEqual(plan_extract_threads(jobs, 8, probe=lambda _p: 400.0), 6)
        self.assertEqual(plan_extract_threads(jobs, 4, probe=lambda _p: 400.0), 4)

    def test_many_small_files_skip_probe_and_cap_two(self) -> None:
        jobs = make_jobs(200, 4 * 1024)
        calls: list[Path] = []

        def probe(path: Path) -> float:
            calls.append(path)
            return 500.0

        self.assertEqual(plan_extract_threads(jobs, 8, probe=probe), 2)
        self.assertEqual(calls, [])

    def test_small_job_does_not_probe(self) -> None:
        jobs = make_jobs(2, 1024)
        calls: list[Path] = []

        def probe(path: Path) -> float:
            calls.append(path)
            return 1.0

        self.assertEqual(plan_extract_threads(jobs, 4, probe=probe), 2)
        self.assertEqual(calls, [])

    def test_probe_failure_keeps_requested(self) -> None:
        jobs = make_jobs(40, 1024 * 1024)
        self.assertEqual(plan_extract_threads(jobs, 4, probe=lambda _p: 0.0), 4)

        def boom(_path: Path) -> float:
            raise OSError("no permission")

        self.assertEqual(plan_extract_threads(jobs, 4, probe=boom), 4)

    def test_empty_jobs(self) -> None:
        self.assertEqual(plan_extract_threads([], 8), 1)


if __name__ == "__main__":
    unittest.main()
