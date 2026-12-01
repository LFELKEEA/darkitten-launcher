"""同一官方版本多实例（新建副本）的行为测试。"""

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


def _make_version(game_dir: Path, version_id: str, payload: dict) -> Path:
    folder = game_dir / "versions" / version_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{version_id}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return folder


VANILLA = {
    "id": "1.21.4",
    "type": "release",
    "releaseTime": "2024-12-03T10:12:57+00:00",
    "mainClass": "net.minecraft.client.main.Main",
    "clientVersion": "1.21.4",
    "assets": "17",
    "downloads": {"client": {"url": "https://example/client.jar", "size": 100}},
}


class CloneVersionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.game_dir = Path(self.tmp.name) / "game"
        _make_version(self.game_dir, "1.21.4", VANILLA)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_clone_creates_independent_folder(self):
        target = V.clone_version_folder(self.game_dir, "1.21.4", "生存服")
        self.assertTrue(target.is_dir())
        self.assertTrue((target / "生存服.json").is_file())

    def test_clone_inherits_from_official_version(self):
        V.clone_version_folder(self.game_dir, "1.21.4", "生存服")
        data = json.loads(
            (self.game_dir / "versions" / "生存服" / "生存服.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(data["id"], "生存服")
        self.assertEqual(data["inheritsFrom"], "1.21.4")
        self.assertEqual(data["clientVersion"], "1.21.4")
        self.assertEqual(data["type"], "release")

    def test_clone_is_not_a_loader_profile(self):
        V.clone_version_folder(self.game_dir, "1.21.4", "生存服")
        summaries = {s.id: s for s in V.scan_versions(self.game_dir)}
        clone = summaries["生存服"]
        self.assertFalse(clone.is_loader_profile)
        self.assertEqual(clone.base_id, "1.21.4")
        self.assertEqual(clone.loader, "")

    def test_clone_can_repeat_many_times(self):
        for i in range(3):
            V.clone_version_folder(self.game_dir, "1.21.4", f"副本{i}")
        ids = {s.id for s in V.scan_versions(self.game_dir)}
        self.assertTrue({"1.21.4", "副本0", "副本1", "副本2"} <= ids)

    def test_duplicate_name_is_rejected(self):
        V.clone_version_folder(self.game_dir, "1.21.4", "生存服")
        with self.assertRaises(V.VersionError):
            V.clone_version_folder(self.game_dir, "1.21.4", "生存服")

    def test_clone_of_merged_instance_stays_self_contained(self):
        merged = dict(VANILLA)
        merged["id"] = "1.21.4-Fabric 0.16.10"
        # 全合并导出必然带自己的加载器库，这正是它与纯官方清单的区别。
        merged["libraries"] = [
            {"name": "net.fabricmc:fabric-loader:0.16.10", "url": "https://maven.fabricmc.net/"},
            {"name": "net.minecraft:client:1.21.4"},
        ]
        merged["arguments"] = {"game": ["--username", "${auth_player_name}"]}
        _make_version(self.game_dir, merged["id"], merged)
        V.clone_version_folder(self.game_dir, merged["id"], "整合包A")
        data = json.loads(
            (self.game_dir / "versions" / "整合包A" / "整合包A.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(data["id"], "整合包A")
        self.assertEqual(data["mainClass"], "net.minecraft.client.main.Main")
        self.assertIn("downloads", data)
        self.assertEqual(len(data["libraries"]), 2)
        self.assertNotIn("inheritsFrom", data)


if __name__ == "__main__":
    unittest.main()
