"""下载与缓存统计累加器测试。"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import content_cache, download_telemetry  # noqa: E402

PAYLOAD = (b"darkitten-telemetry-" * 20000)[: 300 * 1024]


class TelemetryCounterTests(unittest.TestCase):
    def setUp(self) -> None:
        download_telemetry.reset()

    def test_counts_network_and_reuse(self) -> None:
        download_telemetry.note_download(1000)
        download_telemetry.note_download(500)
        download_telemetry.note_download_done()
        download_telemetry.note_cache_hit(3000)
        download_telemetry.note_lan_hit(2000)
        download_telemetry.note_local_reuse(500)
        download_telemetry.note_retry()
        data = download_telemetry.snapshot()
        self.assertEqual(data["download_bytes"], 1500)
        self.assertEqual(data["download_files"], 1)
        self.assertEqual(data["cache_bytes"], 3000)
        self.assertEqual(data["cache_hits"], 1)
        self.assertEqual(data["lan_bytes"], 2000)
        self.assertEqual(data["lan_hits"], 1)
        self.assertEqual(data["local_bytes"], 500)
        self.assertEqual(data["local_hits"], 1)
        self.assertEqual(data["retries"], 1)
        self.assertEqual(data["reused_bytes"], 5500)
        self.assertEqual(data["total_bytes"], 7000)
        self.assertAlmostEqual(data["hit_rate"], 5500 / 7000)
        self.assertAlmostEqual(data["cache_hit_rate"], 2 / 3)

    def test_ignores_non_positive_values(self) -> None:
        download_telemetry.note_download(0)
        download_telemetry.note_download(-5)
        download_telemetry.note_cache_hit(-1)
        data = download_telemetry.snapshot()
        self.assertEqual(data["download_bytes"], 0)
        self.assertEqual(data["cache_hits"], 0)
        self.assertIsNone(data["hit_rate"])
        self.assertIsNone(data["cache_hit_rate"])

    def test_reset_clears_counters(self) -> None:
        download_telemetry.note_download(42)
        download_telemetry.note_retry()
        download_telemetry.reset()
        data = download_telemetry.snapshot()
        self.assertEqual(data["download_bytes"], 0)
        self.assertEqual(data["retries"], 0)


class CacheMaterializeTelemetryTests(unittest.TestCase):
    def setUp(self) -> None:
        download_telemetry.reset()
        self._temp = tempfile.TemporaryDirectory()
        self.base = Path(self._temp.name)
        self._old_root = content_cache.root()
        self._old_enabled = content_cache.enabled()
        content_cache.configure(
            enabled=True, root=self.base / "cache", limit_mb=0
        )
        self.source = self.base / "source.bin"
        self.source.write_bytes(PAYLOAD)
        self.digest = hashlib.sha1(PAYLOAD).hexdigest()
        entry = content_cache.ingest(
            self.source, self.digest, size=len(PAYLOAD), verify=True
        )
        self.assertIsNotNone(entry)

    def tearDown(self) -> None:
        content_cache.configure(
            root=self._old_root, enabled=self._old_enabled
        )
        self._temp.cleanup()

    def test_materialize_counts_cache_hit_once(self) -> None:
        target = self.base / "target.bin"
        self.assertTrue(
            content_cache.materialize(self.digest, target, len(PAYLOAD))
        )
        data = download_telemetry.snapshot()
        self.assertEqual(data["cache_hits"], 1)
        self.assertEqual(data["cache_bytes"], len(PAYLOAD))

    def test_failed_materialize_not_counted(self) -> None:
        target = self.base / "target.bin"
        self.assertFalse(content_cache.materialize("0" * 40, target, 10))
        self.assertEqual(download_telemetry.snapshot()["cache_hits"], 0)


if __name__ == "__main__":
    unittest.main()
