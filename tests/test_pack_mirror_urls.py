"""整合包文件的候选线路：不再补只做跳转的无效镜像。"""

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
    def test_dead_mirrors_are_not_added(self) -> None:
        item = ModrinthFile(path="mods/mod.jar", sha1="", size=1, urls=[CDN])
        urls = _preferred_urls(item)
        # MCIM 与 cdn-raw 只做 301/302 跳转，实测不提速，不再加入候选。
        self.assertEqual(urls, [CDN])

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
