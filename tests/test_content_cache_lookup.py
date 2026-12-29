"""内容缓存命中的大小/时间快速校验测试。"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import content_cache  # noqa: E402

PAYLOAD = (b"darkitten-cache-" * 20000)[: 300 * 1024]


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


class CacheLookupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.base = Path(self._temp.name)
        self._old_root = content_cache.root()
        self._old_enabled = content_cache.enabled()
        content_cache.configure(
            enabled=True, root=self.base / "cache", limit_mb=0
        )
        self.source = self.base / "source.bin"
        self.source.write_bytes(PAYLOAD)
        self.digest = sha1(PAYLOAD)
        entry = content_cache.ingest(
            self.source, self.digest, size=len(PAYLOAD), verify=True
        )
        self.assertIsNotNone(entry)
        self.entry = entry

    def tearDown(self) -> None:
        content_cache.configure(
            root=self._old_root, enabled=self._old_enabled
        )
        self._temp.cleanup()

    def meta(self) -> dict:
        return json.loads(
            content_cache._meta_path(self.entry).read_text(encoding="utf-8")
        )

    def test_meta_records_size_and_mtime(self) -> None:
        meta = self.meta()
        self.assertEqual(meta["size"], len(PAYLOAD))
        self.assertEqual(meta["mtime_ns"], self.entry.stat().st_mtime_ns)

    def test_unchanged_hit_skips_hash(self) -> None:
        with mock.patch.object(
            content_cache,
            "_sha1_matches",
            side_effect=AssertionError("不应重新哈希"),
        ):
            found = content_cache.lookup(self.digest, len(PAYLOAD))
        self.assertEqual(found, self.entry)

    def test_missing_meta_hashes_once_then_caches(self) -> None:
        content_cache._meta_path(self.entry).unlink()
        with mock.patch.object(
            content_cache, "_sha1_matches", return_value=True
        ) as checker:
            self.assertEqual(
                content_cache.lookup(self.digest, len(PAYLOAD)), self.entry
            )
        self.assertEqual(checker.call_count, 1)
        self.assertEqual(
            self.meta()["mtime_ns"], self.entry.stat().st_mtime_ns
        )
        with mock.patch.object(
            content_cache,
            "_sha1_matches",
            side_effect=AssertionError("补写侧车后不应再哈希"),
        ):
            self.assertIsNotNone(
                content_cache.lookup(self.digest, len(PAYLOAD))
            )

    def test_mtime_change_triggers_recheck(self) -> None:
        stat = self.entry.stat()
        os.utime(
            self.entry,
            ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000),
        )
        with mock.patch.object(
            content_cache, "_sha1_matches", return_value=True
        ) as checker:
            found = content_cache.lookup(self.digest, len(PAYLOAD))
        self.assertEqual(found, self.entry)
        self.assertEqual(checker.call_count, 1)
        self.assertEqual(
            self.meta()["mtime_ns"], self.entry.stat().st_mtime_ns
        )

    def test_corruption_is_detected_and_discarded(self) -> None:
        stat = self.entry.stat()
        broken = bytearray(self.entry.read_bytes())
        broken[0] ^= 0xFF
        self.entry.write_bytes(bytes(broken))
        os.utime(
            self.entry,
            ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000),
        )
        self.assertIsNone(content_cache.lookup(self.digest, len(PAYLOAD)))
        self.assertFalse(self.entry.exists())

    def test_verify_false_skips_hash_and_meta(self) -> None:
        content_cache._meta_path(self.entry).unlink()
        with mock.patch.object(
            content_cache,
            "_sha1_matches",
            side_effect=AssertionError("verify=False 不应哈希"),
        ):
            found = content_cache.lookup(
                self.digest, len(PAYLOAD), verify=False
            )
        self.assertEqual(found, self.entry)


if __name__ == "__main__":
    unittest.main()
