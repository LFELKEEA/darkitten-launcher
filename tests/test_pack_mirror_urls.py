"""整合包文件的候选线路：Modrinth CDN 之外要补上 MCIM 等镜像。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.modrinth_pack import ModrinthFile, _preferred_urls  # noqa: E402

CDN = "https://cdn.modrinth.com/data/abc/versions/def/mod.jar"


class PreferredUrlsTests(unittest.TestCase):
    def test_cdn_file_gets_mirrors_after_official(self) -> None:
        item = ModrinthFile(path="mods/mod.jar", sha1="", size=1, urls=[CDN])
        urls = _preferred_urls(item)
        self.assertEqual(urls[0], CDN)
        self.assertIn(
            "https://mod.mcimirror.top/data/abc/versions/def/mod.jar", urls
        )
        self.assertIn(
            "https://cdn-raw.modrinth.com/data/abc/versions/def/mod.jar",
            urls,
        )

    def test_non_modrinth_file_is_untouched(self) -> None:
        forge = "https://maven.minecraftforge.net/net/forge/x.jar"
        item = ModrinthFile(path="mods/x.jar", sha1="", size=1, urls=[forge])
        # 非 Modrinth 域名不能被改写到镜像路径上。
        with mock.patch(
            "darkitten.modrinth_pack._modrinth_fallback_urls",
            return_value=[],
        ):
            urls = _preferred_urls(item)
        self.assertEqual(urls, [forge])


if __name__ == "__main__":
    unittest.main()
