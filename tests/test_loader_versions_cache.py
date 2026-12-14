"""加载器版本列表缓存的单元测试。"""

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

from darkitten import loaders  # noqa: E402


class LoaderVersionCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._path = Path(self._tmp.name) / "cache" / "loader_versions.json"
        self._orig_path = loaders.LOADER_VERSION_CACHE_PATH
        loaders.LOADER_VERSION_CACHE_PATH = self._path
        loaders.clear_loader_version_cache()

    def tearDown(self) -> None:
        loaders.clear_loader_version_cache()
        loaders.LOADER_VERSION_CACHE_PATH = self._orig_path
        self._tmp.cleanup()

    def test_second_call_uses_memory_cache(self) -> None:
        calls: list[tuple[str, str]] = []

        def fake_fetch(kind: str, mc: str) -> list[dict]:
            calls.append((kind, mc))
            return [{"version": "0.17.2", "stable": True}]

        with mock.patch.object(
            loaders, "_fetch_loader_versions", side_effect=fake_fetch
        ):
            first = loaders.loader_versions("fabric", "1.21.4")
            second = loaders.loader_versions("fabric", "1.21.4")

        self.assertEqual(calls, [("fabric", "1.21.4")])
        self.assertEqual(first, second)
        self.assertTrue(self._path.exists())

    def test_disk_cache_is_reused_after_memory_clear(self) -> None:
        with mock.patch.object(
            loaders,
            "_fetch_loader_versions",
            return_value=[{"version": "0.17.2", "stable": True}],
        ):
            loaders.loader_versions("fabric", "1.21.4")

        loaders.clear_loader_version_cache()
        with mock.patch.object(
            loaders, "_fetch_loader_versions", side_effect=AssertionError("不应请求")
        ):
            data = loaders.loader_versions("fabric", "1.21.4")
        self.assertEqual(data, [{"version": "0.17.2", "stable": True}])

    def test_stale_cache_is_used_when_fetch_fails(self) -> None:
        key = loaders._loader_cache_key("fabric", "1.21.4")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(
                {
                    key: {
                        "time": time.time() - 2 * 24 * 3600,
                        "data": [{"version": "old", "stable": True}],
                    }
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(
            loaders,
            "_fetch_loader_versions",
            side_effect=loaders.LoaderError("mirror timeout"),
        ):
            data = loaders.loader_versions("fabric", "1.21.4")
        self.assertEqual(data, [{"version": "old", "stable": True}])

    def test_cache_is_not_used_after_stale_window(self) -> None:
        key = loaders._loader_cache_key("forge", "1.20.1")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(
                {
                    key: {
                        "time": time.time() - 8 * 24 * 3600,
                        "data": [{"version": "old", "stable": False}],
                    }
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(
            loaders,
            "_fetch_loader_versions",
            side_effect=loaders.LoaderError("mirror timeout"),
        ):
            with self.assertRaises(loaders.LoaderError):
                loaders.loader_versions("forge", "1.20.1")
        self.assertIsNone(loaders.cached_loader_versions("forge", "1.20.1"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
