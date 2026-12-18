"""更新清单线路顺序的回归测试：清单必须原地址优先，镜像只做兜底。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import mirrors, updater  # noqa: E402

MANIFEST_URL = "https://lfelkeea.github.io/darkitten-launcher/update.json"
MIRROR_URL = (
    "https://cdn.jsdelivr.net/gh/LFELKEEA/darkitten-launcher@gh-pages/update.json"
)


class _FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False

    def read(self, _size: int = -1) -> bytes:
        return self.payload


class ManifestOrderTests(unittest.TestCase):
    def test_direct_url_tried_before_mirror(self) -> None:
        """即使镜像实测更快，清单也要先读原地址，避免 CDN 旧缓存。"""
        seen: list[str] = []

        def fake_open(target, **_kwargs):
            seen.append(target)
            return _FakeResponse(b'{"version": "9.9.9"}')

        with mock.patch.object(
            mirrors, "candidates", lambda url, **_kw: [MIRROR_URL, url]
        ), mock.patch.object(updater, "http_open", fake_open):
            data = updater.fetch_manifest(MANIFEST_URL)

        self.assertEqual(data.get("version"), "9.9.9")
        self.assertEqual(seen, [MANIFEST_URL])

    def test_mirror_used_when_direct_fails(self) -> None:
        seen: list[str] = []

        def fake_open(target, **_kwargs):
            seen.append(target)
            if target == MANIFEST_URL:
                raise OSError("direct blocked")
            return _FakeResponse(b'{"version": "9.9.9"}')

        with mock.patch.object(
            mirrors, "candidates", lambda url, **_kw: [MIRROR_URL, url]
        ), mock.patch.object(updater, "http_open", fake_open):
            data = updater.fetch_manifest(MANIFEST_URL)

        self.assertEqual(data.get("version"), "9.9.9")
        self.assertEqual(seen, [MANIFEST_URL, MIRROR_URL])

    def test_no_duplicate_targets(self) -> None:
        seen: list[str] = []

        def fake_open(target, **_kwargs):
            seen.append(target)
            raise OSError("down")

        with mock.patch.object(
            mirrors, "candidates", lambda url, **_kw: [url, url]
        ), mock.patch.object(updater, "http_open", fake_open):
            with self.assertRaises(updater.UpdateError):
                updater.fetch_manifest(MANIFEST_URL)

        self.assertEqual(seen, [MANIFEST_URL])


if __name__ == "__main__":
    unittest.main()
