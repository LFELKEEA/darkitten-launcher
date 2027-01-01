"""候选线路探测：死线路不能把镜像的探测结果堵在后面。"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import downloader  # noqa: E402


class ProbeParallelTests(unittest.TestCase):
    def test_dead_first_line_does_not_block_fast_mirror(self):
        def fake(url, cancel_event, guard, limiter):
            if "dead" in url:
                time.sleep(1.5)
                raise TimeoutError("timed out")
            return 7 * 1024 * 1024, True

        with patch.object(downloader, "_probe_once", side_effect=fake):
            started = time.monotonic()
            total, supports_range = downloader._probe(
                [
                    "https://dead.example/x.jar",
                    "https://fast.example/x.jar",
                ],
                None,
            )
            elapsed = time.monotonic() - started
        self.assertEqual(total, 7 * 1024 * 1024)
        self.assertTrue(supports_range)
        self.assertLess(elapsed, 1.0)

    def test_waits_briefly_for_range_capable_mirror(self):
        def fake(url, cancel_event, guard, limiter):
            if "norange" in url:
                return 500, False
            time.sleep(0.4)
            return 500, True

        with patch.object(downloader, "_probe_once", side_effect=fake):
            started = time.monotonic()
            total, supports_range = downloader._probe(
                [
                    "https://norange.example/x.jar",
                    "https://range.example/x.jar",
                ],
                None,
            )
            elapsed = time.monotonic() - started
        self.assertEqual(total, 500)
        self.assertTrue(supports_range)
        self.assertGreaterEqual(elapsed, 0.3)

    def test_single_line_keeps_retry(self):
        calls: list[str] = []

        def fake(url, cancel_event, guard, limiter):
            calls.append(url)
            if len(calls) == 1:
                raise TimeoutError("first")
            return 123, False

        with patch.object(downloader, "_probe_once", side_effect=fake):
            total, supports_range = downloader._probe(
                "https://only.example/x.jar", None
            )
        self.assertEqual(total, 123)
        self.assertFalse(supports_range)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
