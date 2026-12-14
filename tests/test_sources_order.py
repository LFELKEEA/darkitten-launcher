"""下载源排序与状态缓存的单元测试，全部离线运行。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import sources  # noqa: E402


class OrderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "source_health.json"
        mock.patch.object(sources, "STATE_PATH", str(self.path)).start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.tmp.cleanup)
        sources._state_cache = None
        sources._throughput.clear()

    def _write(self, official_ms: int, bmclapi_ms: int) -> None:
        state = {
            "updated": 0.0,
            "sources": {
                source: {
                    "ok": True,
                    "latency_ms": latency,
                    "checked_at": time.time(),
                    "failures": 0,
                    "blocked_until": 0.0,
                }
                for source, latency in (
                    ("official", official_ms),
                    ("bmclapi", bmclapi_ms),
                )
            },
        }
        sources._state_cache = None
        self.path.write_text(json.dumps(state), encoding="utf-8")

    def test_low_latency_first_without_throughput(self) -> None:
        self._write(400, 80)
        self.assertEqual(sources.order_sources("auto"), ["bmclapi", "official"])

    def test_measured_throughput_beats_latency(self) -> None:
        self._write(400, 80)
        # 官方源延迟高，但实测 4 MB/s；镜像延迟低，实测只有 0.5 MB/s。
        sources.note_throughput(
            "https://resources.download.minecraft.net/aa/aa", 4 * 1024 * 1024, 1.0
        )
        sources.note_throughput(
            "https://bmclapi2.bangbang93.com/assets/aa/aa", 1024 * 1024, 2.0
        )
        self.assertEqual(sources.order_sources("auto")[0], "official")

    def test_small_samples_are_ignored(self) -> None:
        self._write(400, 80)
        sources.note_throughput(
            "https://resources.download.minecraft.net/aa/aa", 64 * 1024, 0.01
        )
        self.assertEqual(sources.order_sources("auto")[0], "bmclapi")

    def test_state_cache_avoids_repeated_disk_reads(self) -> None:
        self._write(400, 80)
        self.assertEqual(sources.order_sources("auto"), ["bmclapi", "official"])
        # 缓存生效后，即使文件消失也能继续给出同样的排序结果。
        self.path.unlink()
        self.assertEqual(sources.order_sources("auto"), ["bmclapi", "official"])

    def test_explicit_source_keeps_user_choice(self) -> None:
        self._write(400, 80)
        self.assertEqual(
            sources.order_sources("official"), ["official", "bmclapi"]
        )


if __name__ == "__main__":
    unittest.main()
