"""哈希结果缓存的命中、失效与持久化测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import hash_cache  # noqa: E402


class HashCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cache_path = self.root / "cache" / "hashes.json"
        hash_cache.configure(self.cache_path)
        hash_cache.clear()

    def tearDown(self) -> None:
        hash_cache.configure(None)
        self._tmp.cleanup()

    def test_miss_then_hit(self) -> None:
        target = self.root / "a.jar"
        target.write_bytes(b"payload")
        self.assertIsNone(hash_cache.lookup(target))
        hash_cache.remember(target, "sha1-value", "sha256-value", size=7)
        self.assertEqual(
            hash_cache.lookup(target), ("sha1-value", "sha256-value", 7)
        )

    def test_size_or_mtime_change_invalidates(self) -> None:
        target = self.root / "a.jar"
        target.write_bytes(b"payload")
        hash_cache.remember(target, "s1", "s256", size=7)
        time.sleep(0.002)
        target.write_bytes(b"payload-changed")
        self.assertIsNone(hash_cache.lookup(target))

    def test_remember_rejects_wrong_size(self) -> None:
        target = self.root / "a.jar"
        target.write_bytes(b"payload")
        hash_cache.remember(target, "s1", "s256", size=999)
        self.assertIsNone(hash_cache.lookup(target))

    def test_flush_and_reload(self) -> None:
        target = self.root / "a.jar"
        target.write_bytes(b"payload")
        hash_cache.remember(target, "s1", "s256", size=7)
        self.assertTrue(hash_cache.flush())
        self.assertFalse(hash_cache.flush())
        raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["format"], 1)
        self.assertEqual(raw["entries"][str(target)]["sha1"], "s1")

        hash_cache.configure(None)
        hash_cache.configure(self.cache_path)
        self.assertEqual(hash_cache.lookup(target), ("s1", "s256", 7))

    def test_corrupt_cache_does_not_raise(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text("{not json", encoding="utf-8")
        hash_cache.configure(None)
        hash_cache.configure(self.cache_path)
        target = self.root / "a.jar"
        target.write_bytes(b"payload")
        self.assertIsNone(hash_cache.lookup(target))
        hash_cache.remember(target, "s1", "s256", size=7)
        self.assertEqual(hash_cache.lookup(target), ("s1", "s256", 7))

    def test_stats(self) -> None:
        target = self.root / "a.jar"
        target.write_bytes(b"payload")
        hash_cache.remember(target, "s1", "s256", size=7)
        self.assertEqual(hash_cache.stats()["entries"], 1)


if __name__ == "__main__":
    unittest.main()
