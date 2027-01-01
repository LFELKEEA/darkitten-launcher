"""删除游戏版本与删除加载器互不干扰：依赖分析与配置清理。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import versions as V  # noqa: E402


VANILLA = {
    "id": "1.21.4",
    "type": "release",
    "releaseTime": "2024-12-03T10:12:57+00:00",
    "mainClass": "net.minecraft.client.main.Main",
    "clientVersion": "1.21.4",
}

FORGE_PROFILE = {
    "id": "1.21.4-forge-47.2.0",
    "inheritsFrom": "1.21.4",
    "mainClass": "net.minecraftforge.client.loader.Bootstrap",
    "libraries": [{"name": "net.minecraftforge:forge:47.2.0"}],
}

INSTANCE = {
    "id": "整合包实例",
    "inheritsFrom": "1.21.4-forge-47.2.0",
}


def _make_version(game_dir: Path, version_id: str, payload: dict) -> Path:
    folder = game_dir / "versions" / version_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{version_id}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return folder


class _FakeConfig:
    def __init__(self) -> None:
        self.last_version = ""
        self.version_loaders = {}
        self.saved = 0

    def save(self) -> None:
        self.saved += 1


class ScanDependentsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.game = Path(self.tmp.name)

    def test_only_loader_shell_depends_on_vanilla(self) -> None:
        _make_version(self.game, "1.21.4", VANILLA)
        _make_version(self.game, "1.21.4-forge-47.2.0", FORGE_PROFILE)

        dependents = V.dependent_versions(self.game, "1.21.4")
        self.assertEqual(dependents, ["1.21.4-forge-47.2.0"])

        scanned = V.scan_versions(self.game)
        profile = next(
            item for item in scanned if item.id == "1.21.4-forge-47.2.0"
        )
        self.assertTrue(profile.is_loader_profile)
        self.assertEqual(profile.base_id, "1.21.4")

    def test_instance_chains_back_to_vanilla(self) -> None:
        _make_version(self.game, "1.21.4", VANILLA)
        _make_version(self.game, "1.21.4-forge-47.2.0", FORGE_PROFILE)
        _make_version(self.game, "整合包实例", INSTANCE)

        dependents = set(V.dependent_versions(self.game, "1.21.4"))
        self.assertEqual(
            dependents, {"1.21.4-forge-47.2.0", "整合包实例"}
        )
        self.assertEqual(
            V.dependent_versions(self.game, "1.21.4-forge-47.2.0"),
            ["整合包实例"],
        )

        scanned = V.scan_versions(self.game)
        instance = next(item for item in scanned if item.id == "整合包实例")
        self.assertFalse(instance.is_loader_profile)
        self.assertEqual(instance.loader, "Forge")


class ForgetDeletedVersionTests(unittest.TestCase):
    def test_deleting_game_version_keeps_loaders(self) -> None:
        config = _FakeConfig()
        config.last_version = "1.21.4"
        config.version_loaders = {
            "1.21.4": "1.21.4-forge-47.2.0",
            "整合包实例": "1.21.4-forge-47.2.0",
        }

        changed = V.forget_deleted_version(config, "1.21.4", False)

        self.assertTrue(changed)
        self.assertEqual(config.last_version, "")
        # 只清了它自己的绑定，加载器配置本身和别的实例都不受影响。
        self.assertEqual(
            config.version_loaders, {"整合包实例": "1.21.4-forge-47.2.0"}
        )

    def test_deleting_loader_rebinds_games_without_touching_them(self) -> None:
        config = _FakeConfig()
        config.last_version = "1.21.4"
        config.version_loaders = {
            "1.21.4": "1.21.4-forge-47.2.0",
            "我的生存": "1.21.4-forge-47.2.0",
            "另一个实例": "1.21.4-fabric-0.16.0",
        }

        changed = V.forget_deleted_version(
            config, "1.21.4-forge-47.2.0", True
        )

        self.assertTrue(changed)
        # 删加载器只解绑，游戏版本仍保留，最近使用版本也不变。
        self.assertEqual(config.last_version, "1.21.4")
        self.assertEqual(
            config.version_loaders, {"另一个实例": "1.21.4-fabric-0.16.0"}
        )

    def test_unrelated_config_is_untouched(self) -> None:
        config = _FakeConfig()
        config.last_version = "1.21.4"
        config.version_loaders = {"整合包实例": "1.21.4-forge-47.2.0"}

        changed = V.forget_deleted_version(config, "1.20.1", False)

        self.assertFalse(changed)
        self.assertEqual(config.last_version, "1.21.4")
        self.assertEqual(
            config.version_loaders, {"整合包实例": "1.21.4-forge-47.2.0"}
        )


if __name__ == "__main__":
    unittest.main()
