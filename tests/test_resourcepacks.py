from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.resourcepacks import (  # noqa: E402
    DISABLED_DIR,
    ResourcePack,
    import_resource_pack,
    list_resource_packs,
    toggle_resource_pack,
)

META = {
    "pack": {
        "pack_format": 34,
        "description": {"text": "樱花材质 · 粉粉的"},
    }
}


def _write_zip(path: Path, prefix: str = "", pack_meta: dict | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(prefix + "pack.mcmeta", json.dumps(pack_meta or META))
        zf.writestr(prefix + "pack.png", b"\x89PNG\r\n\x1a\nfake")
        zf.writestr(prefix + "assets/minecraft/textures/block/stone.png", b"x")


def _write_folder(path: Path, pack_meta: dict | None = None) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "pack.mcmeta").write_text(
        json.dumps(pack_meta or META), encoding="utf-8"
    )
    (path / "pack.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    nested = path / "assets" / "minecraft"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "stone.png").write_bytes(b"x")


class ListResourcePacksTests(unittest.TestCase):
    def test_lists_enabled_disabled_and_broken(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_zip(root / "sakura.zip")
            _write_zip(root / "winter.zip.disabled")
            _write_folder(root / "folderpack")
            _write_folder(root / DISABLED_DIR / "offpack")
            (root / "broken.zip").write_bytes(b"not a zip")
            (root / "ignore.txt").write_text("x", encoding="utf-8")

            packs = {pack.filename: pack for pack in list_resource_packs(root)}

            sakura = packs["sakura.zip"]
            self.assertTrue(sakura.enabled)
            self.assertEqual(sakura.name, "sakura")
            self.assertEqual(sakura.pack_format, 34)
            self.assertEqual(sakura.description, "樱花材质 · 粉粉的")
            self.assertTrue(sakura.icon_bytes)
            self.assertGreater(sakura.size_bytes, 0)

            winter = packs["winter.zip.disabled"]
            self.assertFalse(winter.enabled)
            self.assertEqual(winter.name, "winter")

            folder = packs["folderpack"]
            self.assertTrue(folder.is_dir)
            self.assertTrue(folder.enabled)
            self.assertEqual(folder.pack_format, 34)

            offpack = packs["offpack"]
            self.assertFalse(offpack.enabled)
            self.assertTrue(offpack.is_dir)

            broken = packs["broken.zip"]
            self.assertTrue(broken.error)

            self.assertNotIn("ignore.txt", packs)
            # 启用的排在禁用前面
            ordered = [item.enabled for item in list_resource_packs(root)]
            first_disabled = ordered.index(False)
            self.assertTrue(all(ordered[:first_disabled]))
            self.assertFalse(any(ordered[first_disabled:]))

    def test_wrapped_zip_metadata_is_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_zip(root / "wrapped.zip", prefix="NicePack/")
            pack = list_resource_packs(root)[0]
            self.assertEqual(pack.pack_format, 34)
            self.assertEqual(pack.description, "樱花材质 · 粉粉的")

    def test_missing_directory_returns_empty(self) -> None:
        self.assertEqual(list_resource_packs(Path("Z:/definitely-missing")), [])


class ToggleResourcePackTests(unittest.TestCase):
    def test_zip_toggle_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_zip(root / "sakura.zip")
            pack = list_resource_packs(root)[0]
            toggle_resource_pack(pack)
            self.assertTrue((root / "sakura.zip.disabled").is_file())
            disabled = list_resource_packs(root)[0]
            self.assertFalse(disabled.enabled)
            toggle_resource_pack(disabled)
            self.assertTrue((root / "sakura.zip").is_file())

    def test_folder_toggle_uses_disabled_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_folder(root / "folderpack")
            pack = list_resource_packs(root)[0]
            toggle_resource_pack(pack)
            self.assertFalse((root / "folderpack").exists())
            self.assertTrue((root / DISABLED_DIR / "folderpack" / "pack.mcmeta").is_file())
            disabled = [
                item for item in list_resource_packs(root) if not item.enabled
            ][0]
            toggle_resource_pack(disabled)
            self.assertTrue((root / "folderpack" / "pack.mcmeta").is_file())
            self.assertFalse((root / DISABLED_DIR / "folderpack").exists())

    def test_toggle_conflict_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_zip(root / "sakura.zip")
            _write_zip(root / "sakura.zip.disabled")
            pack = [item for item in list_resource_packs(root) if item.enabled][0]
            with self.assertRaises(FileExistsError):
                toggle_resource_pack(pack)


class ImportResourcePackTests(unittest.TestCase):
    def test_import_root_zip_keeps_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "src" / "sakura.zip"
            _write_zip(source)
            dest = root / "resourcepacks"
            target = import_resource_pack(source, dest)
            self.assertEqual(target, dest / "sakura.zip")
            self.assertTrue(zipfile.is_zipfile(target))

    def test_import_wrapped_zip_extracts_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "src" / "wrapped.zip"
            _write_zip(source, prefix="NicePack/")
            dest = root / "resourcepacks"
            target = import_resource_pack(source, dest)
            self.assertEqual(target, dest / "NicePack")
            self.assertTrue((target / "pack.mcmeta").is_file())
            self.assertTrue((target / "pack.png").is_file())
            self.assertFalse((target / "wrapped.zip").exists())

    def test_import_folder_and_duplicate_naming(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "src" / "folderpack"
            _write_folder(source)
            dest = root / "resourcepacks"
            first = import_resource_pack(source, dest)
            second = import_resource_pack(source, dest)
            self.assertEqual(first.name, "folderpack")
            self.assertEqual(second.name, "folderpack (2)")
            self.assertNotEqual(first, second)
            self.assertTrue((second / "pack.mcmeta").is_file())
            self.assertEqual(
                len(list_resource_packs(dest)), 2
            )

    def test_wrapped_zip_rejects_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "src" / "evil.zip"
            source.parent.mkdir(parents=True)
            with zipfile.ZipFile(source, "w") as zf:
                zf.writestr("Evil/pack.mcmeta", json.dumps(META))
                zf.writestr("Evil/../../outside.txt", b"x")
                zf.writestr("Evil/a\\..\\..\\escaped.txt", b"x")
            dest = root / "resourcepacks"
            target = import_resource_pack(source, dest)
            self.assertTrue((target / "pack.mcmeta").is_file())
            self.assertFalse((root / "outside.txt").exists())
            self.assertFalse((root / "escaped.txt").exists())
            self.assertFalse((dest / "outside.txt").exists())

    def test_rejects_non_pack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "bad.zip"
            with zipfile.ZipFile(bad, "w") as zf:
                zf.writestr("readme.txt", "hi")
            with self.assertRaises(Exception):
                import_resource_pack(bad, root / "resourcepacks")

    def test_imported_pack_appears_as_disabled_after_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "src" / "sakura.zip"
            _write_zip(source)
            dest = root / "resourcepacks"
            target = import_resource_pack(source, dest)
            pack = ResourcePack(path=target, name="sakura", enabled=True)
            toggle_resource_pack(pack)
            items = list_resource_packs(dest)
            self.assertEqual(len(items), 1)
            self.assertFalse(items[0].enabled)


if __name__ == "__main__":
    unittest.main()
