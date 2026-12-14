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


class InstanceLoaderRewriteTests(unittest.TestCase):
    """游戏实例直接继承加载器 profile 时，切换加载器要原地改写。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.game_dir = Path(self.tmp.name) / "game"
        _make_version(self.game_dir, "1.21.4", VANILLA)
        _make_version(
            self.game_dir,
            "fabric-loader-0.16.10-1.21.4",
            {
                "id": "fabric-loader-0.16.10-1.21.4",
                "inheritsFrom": "1.21.4",
                "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
                "libraries": [
                    {"name": "net.fabricmc:fabric-loader:0.16.10"}
                ],
            },
        )
        _make_version(
            self.game_dir,
            "生存整合包",
            {
                "id": "生存整合包",
                "type": "release",
                "inheritsFrom": "fabric-loader-0.16.10-1.21.4",
            },
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _json(self, version_id: str) -> dict:
        path = self.game_dir / "versions" / version_id / f"{version_id}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_instance_profile_is_detected(self):
        self.assertEqual(
            V.instance_loader_profile(self.game_dir, "生存整合包"),
            "fabric-loader-0.16.10-1.21.4",
        )
        self.assertEqual(
            V.instance_loader_profile(
                self.game_dir, "fabric-loader-0.16.10-1.21.4"
            ),
            "",
        )

    def test_switch_installs_new_profile_parent(self):
        _make_version(
            self.game_dir,
            "fabric-loader-0.20.1-1.21.4",
            {
                "id": "fabric-loader-0.20.1-1.21.4",
                "inheritsFrom": "1.21.4",
                "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
                "libraries": [
                    {"name": "net.fabricmc:fabric-loader:0.20.1"}
                ],
            },
        )
        changed = V.set_instance_loader(
            self.game_dir, "生存整合包", "fabric-loader-0.20.1-1.21.4"
        )
        self.assertTrue(changed)
        self.assertEqual(
            self._json("生存整合包")["inheritsFrom"],
            "fabric-loader-0.20.1-1.21.4",
        )
        # 实例还是同一个版本，没有新建游戏版本
        self.assertEqual(
            {s.id for s in V.scan_versions(self.game_dir)},
            {
                "1.21.4",
                "fabric-loader-0.16.10-1.21.4",
                "fabric-loader-0.20.1-1.21.4",
                "生存整合包",
            },
        )
        summary = next(
            s for s in V.scan_versions(self.game_dir) if s.id == "生存整合包"
        )
        self.assertFalse(summary.is_loader_profile)
        self.assertEqual(summary.base_id, "1.21.4")
        self.assertEqual(summary.loader, "Fabric")

    def test_switch_back_to_vanilla_keeps_instance(self):
        self.assertTrue(
            V.set_instance_loader(self.game_dir, "生存整合包", "")
        )
        self.assertEqual(self._json("生存整合包")["inheritsFrom"], "1.21.4")
        summary = next(
            s for s in V.scan_versions(self.game_dir) if s.id == "生存整合包"
        )
        self.assertEqual(summary.loader, "")
        self.assertEqual(summary.base_id, "1.21.4")

    def test_plain_vanilla_version_is_not_rewritten(self):
        self.assertFalse(
            V.set_instance_loader(
                self.game_dir, "1.21.4", "fabric-loader-0.16.10-1.21.4"
            )
        )


if __name__ == "__main__":
    unittest.main()
