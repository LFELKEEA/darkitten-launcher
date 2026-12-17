"""多版本合集与本地直解压导入的单元测试，全部离线运行。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import local_import, version_zip  # noqa: E402

VANILLA_JSON = {
    "id": "1.21.11",
    "type": "release",
    "mainClass": "net.minecraft.client.main.Main",
    "libraries": [],
    "arguments": {"game": [], "jvm": []},
    "downloads": {"client": {"url": "https://example/client.jar", "size": 4}},
}


def _write_version(folder: Path, version_id: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    payload = dict(VANILLA_JSON)
    payload["id"] = version_id
    (folder / f"{version_id}.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )
    (folder / f"{version_id}.jar").write_bytes(b"JAR!")


def _make_pack(path: Path, versions: list[str]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for version_id in versions:
            payload = dict(VANILLA_JSON)
            payload["id"] = version_id
            zf.writestr(
                f"versions/{version_id}/{version_id}.json", json.dumps(payload)
            )
            zf.writestr(f"versions/{version_id}/{version_id}.jar", b"JAR!")
        zf.writestr("libraries/foo/bar.jar", b"LIB")
    return path


def _make_pack_with_loader(path: Path) -> Path:
    """原版 + 一条 inheritsFrom 指向原版的加载器配置，模拟真实分享包。"""
    profile_id = "fabric-loader-0.20.1-1.21.11"
    with zipfile.ZipFile(path, "w") as zf:
        vanilla = dict(VANILLA_JSON)
        vanilla["id"] = "1.21.11"
        zf.writestr("1.21.11/1.21.11.json", json.dumps(vanilla))
        zf.writestr("1.21.11/1.21.11.jar", b"JAR!")
        profile = {
            "id": profile_id,
            "inheritsFrom": "1.21.11",
            "jar": "1.21.11",
            "mainClass": "net.fabricmc.loader.impl.launch.knot.KnotClient",
            "libraries": [],
            "arguments": {"game": [], "jvm": []},
        }
        zf.writestr(f"{profile_id}/{profile_id}.json", json.dumps(profile))
        zf.writestr(f"{profile_id}/{profile_id}.jar", b"JAR!")
    return path


class ContainerDetectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_self_version_folder_stays_single(self) -> None:
        folder = self.root / "1.21.11"
        _write_version(folder, "1.21.11")
        info = local_import.detect_local_import(folder)
        self.assertEqual(info.kind, "version_folder")

    def test_folder_with_two_version_folders(self) -> None:
        source = self.root / "包"
        _write_version(source / "A", "A")
        _write_version(source / "B", "B")
        info = local_import.detect_local_import(source)
        self.assertEqual(info.kind, "container")
        self.assertEqual(len(info.container_items), 2)
        self.assertEqual(
            {item.version_id for item in info.container_items}, {"A", "B"}
        )

    def test_folder_with_version_zip(self) -> None:
        source = self.root / "下载"
        source.mkdir()
        _make_pack(source / "1.21.11.zip", ["1.21.11"])
        info = local_import.detect_local_import(source)
        self.assertEqual(info.kind, "container")
        self.assertEqual(info.container_items[0].kind, "version_zip")
        self.assertEqual(
            info.container_items[0].json_member,
            "versions/1.21.11/1.21.11.json",
        )

    def test_folder_with_mixed_folder_and_zip(self) -> None:
        source = self.root / "混合"
        _write_version(source / "1.20.1", "1.20.1")
        _make_pack(source / "1.21.11.zip", ["1.21.11"])
        info = local_import.detect_local_import(source)
        self.assertEqual(info.kind, "container")
        self.assertEqual(len(info.container_items), 2)
        kinds = {item.kind for item in info.container_items}
        self.assertEqual(kinds, {"version_folder", "version_zip"})


class ContainerImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.game = self.root / "game"
        self.game.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_import_two_folders(self) -> None:
        source = self.root / "包"
        _write_version(source / "A", "A")
        _write_version(source / "B", "B")
        info = local_import.detect_local_import(source)
        result = local_import.import_container(
            info.container_items, self.game, complete=False
        )
        self.assertEqual(sorted(result.imported), ["A", "B"])
        self.assertEqual(result.errors, [])
        self.assertTrue((self.game / "versions" / "A" / "A.json").is_file())
        self.assertTrue((self.game / "versions" / "B" / "B.jar").is_file())

    def test_import_zip_with_two_candidates(self) -> None:
        archive = _make_pack(self.root / "pack.zip", ["A", "B"])
        info = version_zip.inspect_version_zip(archive)
        items = [
            local_import.ContainerItem(
                path=archive,
                kind="version_zip",
                title=candidate.version_id,
                version_id=candidate.version_id,
                json_member=candidate.json_member,
            )
            for candidate in info.candidates
        ]
        result = local_import.import_container(
            items, self.game, complete=False
        )
        self.assertEqual(sorted(result.imported), ["A", "B"])
        # 压缩包根部的 libraries 直接落到游戏根目录，不走下载。
        self.assertTrue((self.game / "libraries" / "foo" / "bar.jar").is_file())

    def test_duplicate_version_gets_suffix(self) -> None:
        existing = self.game / "versions" / "A"
        existing.mkdir(parents=True)
        (existing / "A.json").write_text("{}", encoding="utf-8")
        source = self.root / "包"
        _write_version(source / "A", "A")
        _write_version(source / "B", "B")
        info = local_import.detect_local_import(source)
        result = local_import.import_container(
            info.container_items, self.game, complete=False
        )
        self.assertEqual(sorted(result.imported), ["A-2", "B"])
        self.assertTrue((self.game / "versions" / "A-2" / "A-2.json").is_file())

    def test_renamed_parent_rewrites_child_inherits(self) -> None:
        existing = self.game / "versions" / "1.21.11"
        existing.mkdir(parents=True)
        (existing / "1.21.11.json").write_text("{}", encoding="utf-8")
        archive = _make_pack_with_loader(self.root / "pack.zip")
        info = version_zip.inspect_version_zip(archive)
        items = [
            local_import.ContainerItem(
                path=archive,
                kind="version_zip",
                title=candidate.version_id,
                version_id=candidate.version_id,
                json_member=candidate.json_member,
            )
            for candidate in info.candidates
        ]
        result = local_import.import_container(
            items, self.game, complete=False
        )
        self.assertIn("1.21.11-2", result.imported)
        profile = next(
            version for version in result.imported if version.startswith("fabric")
        )
        data = json.loads(
            (
                self.game / "versions" / profile / f"{profile}.json"
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(data["inheritsFrom"], "1.21.11-2")
        self.assertEqual(data["jar"], "1.21.11-2")


class SmartCompleteTests(unittest.TestCase):
    """包内完整时不进入 Installer，缺文件时才联网补齐。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.game = self.root / "game"
        self.game.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_complete_zip_skips_installer(self) -> None:
        archive = _make_pack(self.root / "pack.zip", ["A"])
        fake = mock.Mock()
        with mock.patch.object(
            version_zip, "installation_ready", return_value=True
        ):
            version_zip.import_version_zip(
                archive, self.game, "A", complete=True, installer=fake
            )
        fake.install.assert_not_called()
        self.assertTrue((self.game / "versions" / "A" / "A.json").is_file())

    def test_incomplete_zip_runs_installer(self) -> None:
        archive = _make_pack(self.root / "pack.zip", ["A"])
        fake = mock.Mock()
        with mock.patch.object(
            version_zip, "installation_ready", return_value=False
        ):
            version_zip.import_version_zip(
                archive, self.game, "A", complete=True, installer=fake
            )
        fake.install.assert_called_once_with("A")

    def test_complete_folder_skips_installer(self) -> None:
        source = self.root / "src"
        _write_version(source, "A")
        fake = mock.Mock()
        with mock.patch.object(
            local_import, "installation_ready", return_value=True
        ):
            local_import.import_version_folder(
                source, self.game, "A", complete=True, installer=fake
            )
        fake.install.assert_not_called()

    def test_parallel_folder_copy_imports_every_file(self) -> None:
        source = self.root / "src"
        _write_version(source, "A")
        nested = source / "libraries" / "demo"
        nested.mkdir(parents=True)
        for index in range(12):
            (nested / f"lib{index}.jar").write_bytes(b"x" * (index + 1))
        progress: list[int] = []
        with mock.patch.object(
            local_import, "installation_ready", return_value=True
        ):
            result = local_import.import_version_folder(
                source,
                self.game,
                "A",
                complete=True,
                threads=4,
                progress_cb=lambda percent, _message: progress.append(percent),
            )
        version_dir = self.game / "versions" / "A"
        self.assertTrue((version_dir / "A.json").is_file())
        self.assertTrue((version_dir / "A.jar").is_file())
        self.assertEqual(len(list(nested.glob("*.jar"))), 12)
        self.assertEqual(
            len(list((version_dir / "libraries" / "demo").glob("*.jar"))), 12
        )
        self.assertEqual(result.imported_files, 14)
        self.assertEqual(progress[-1], 100)


if __name__ == "__main__":
    unittest.main()
