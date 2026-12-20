"""installer.mirror_urls 的线路候选测试，全部离线运行。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import installer, sources  # noqa: E402

OBJECT_URL = (
    "https://piston-data.mojang.com/v1/objects/"
    "0123456789abcdef0123456789abcdef01234567/client.jar"
)
BMCL_OBJECT_URL = (
    "https://bmclapi2.bangbang93.com/v1/objects/"
    "0123456789abcdef0123456789abcdef01234567/client.jar"
)


class InstallerMirrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state = Path(self.tmp.name) / "source_health.json"
        patcher = mock.patch.object(sources, "STATE_PATH", state)
        patcher.start()
        self.addCleanup(patcher.stop)
        sources._state_cache = None
        self.addCleanup(setattr, sources, "_state_cache", None)

    def test_piston_data_objects_get_bmclapi_candidate(self) -> None:
        routes = installer.mirror_urls(OBJECT_URL, "official")
        self.assertEqual(routes[0], OBJECT_URL)
        self.assertIn(BMCL_OBJECT_URL, routes)

    def test_piston_data_bmclapi_preference_puts_mirror_first(self) -> None:
        routes = installer.mirror_urls(OBJECT_URL, "bmclapi")
        self.assertEqual(routes[0], BMCL_OBJECT_URL)
        self.assertIn(OBJECT_URL, routes)

    def test_piston_data_mapping_keeps_other_objects(self) -> None:
        url = (
            "https://piston-data.mojang.com/v1/objects/"
            "abcdefabcdefabcdefabcdefabcdefabcdefabcd/server.jar"
        )
        routes = installer.mirror_urls(url, "official")
        self.assertIn(
            "https://bmclapi2.bangbang93.com/v1/objects/"
            "abcdefabcdefabcdefabcdefabcdefabcdefabcd/server.jar",
            routes,
        )

    def test_is_mirror_url(self) -> None:
        self.assertTrue(installer.is_mirror_url(BMCL_OBJECT_URL))
        self.assertTrue(
            installer.is_mirror_url(
                "https://bmclapi2.bangbang93.com/version/1.20.1/client"
            )
        )
        self.assertFalse(installer.is_mirror_url(OBJECT_URL))


if __name__ == "__main__":
    unittest.main()
