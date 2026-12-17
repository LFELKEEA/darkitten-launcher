"""发布包安全约束：不能内置游戏版本、加载器、运行数据或存档。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "website"
if str(SITE) not in sys.path:
    sys.path.insert(0, str(SITE))

import build_release  # noqa: E402


class PackageScopeTests(unittest.TestCase):
    def test_game_content_is_excluded(self) -> None:
        for relative in (
            "minecraft/versions/1.21.11/1.21.11.json",
            "minecraft/libraries/net/fabricmc/fabric-loader/0.20.1/fabric-loader.jar",
            "minecraft/assets/indexes/21.json",
            "minecraft/mods/example.jar",
            "servers/MyServer/server.properties",
            "runtime/java/bin/java.exe",
            "updates/DKL-1.27.9-update.zip",
            "cache/downloads/pack.zip",
        ):
            with self.subTest(relative=relative):
                self.assertFalse(build_release.source_include(Path(relative)))

    def test_launcher_code_is_included(self) -> None:
        for relative in (
            "app.py",
            "darkitten/companion.py",
            "assets/icon.ico",
            "tools/enchcracker/enchcracker-1.6.jar",
        ):
            with self.subTest(relative=relative):
                self.assertTrue(build_release.source_include(Path(relative)))

    def test_private_runtime_data_is_excluded(self) -> None:
        for name in (
            "config.json",
            "social.json",
            "oc_ai.json",
            "oc_memory.json",
            "judgement.json",
        ):
            with self.subTest(name=name):
                self.assertFalse(build_release.source_include(Path(name)))

    def test_repository_package_has_no_game_dirs(self) -> None:
        blocked = {
            "minecraft",
            "servers",
            "runtime",
            "updates",
            "cache",
            "logs",
            "skins",
            "pyruntime",
        }
        for relative in build_release.package_files(ROOT):
            with self.subTest(path=relative.as_posix()):
                self.assertFalse(blocked & set(relative.parts))


if __name__ == "__main__":
    unittest.main()
