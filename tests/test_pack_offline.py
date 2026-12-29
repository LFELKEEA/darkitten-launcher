from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.packs import (  # noqa: E402
    OFFLINE_FULL,
    PACK_FORMAT_VERSION,
    PackIncompleteError,
    PackError,
    PackOptions,
    check_runtime_files,
    export_pack,
    import_pack,
    inspect_pack,
)
from darkitten.versions import check_installation, resolve_version


class FakeInstaller:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def install(self, version_id: str) -> None:
        self.calls.append(version_id)


def make_version(game_dir: Path, version_id: str = "Test") -> Path:
    version_dir = game_dir / "versions" / version_id
    version_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "id": version_id,
        "type": "release",
        "mainClass": "net.minecraft.client.main.Main",
        "jar": version_id,
        "assetIndex": {"id": "test-assets"},
    }
    (version_dir / f"{version_id}.json").write_text(
        json.dumps(data), encoding="utf-8"
    )
    (version_dir / f"{version_id}.jar").write_bytes(b"client-jar")
    (game_dir / "assets" / "indexes").mkdir(parents=True, exist_ok=True)
    (game_dir / "assets" / "indexes" / "test-assets.json").write_text(
        json.dumps({"objects": {}}), encoding="utf-8"
    )
    return version_dir


def digest(data: bytes) -> tuple[str, str]:
    return hashlib.sha1(data).hexdigest(), hashlib.sha256(data).hexdigest()


class PackOfflineTests(unittest.TestCase):
    def test_light_roundtrip_records_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            target = root / "target"
            version_dir = make_version(game)
            (version_dir / "mods").mkdir()
            payload = b"mod-payload" * 100
            (version_dir / "mods" / "a.jar").write_bytes(payload)
            (version_dir / "config").mkdir()
            (version_dir / "config" / "x.txt").write_text("hello", encoding="utf-8")

            pack = root / "base.dklpack"
            export_pack(game, "Test", pack, name="Base", isolated=True)
            info = inspect_pack(pack)
            self.assertEqual(info.format_version, PACK_FORMAT_VERSION)
            self.assertFalse(info.is_full_offline)
            self.assertEqual(info.counts.get("mods"), 1)
            self.assertEqual(info.counts.get("config"), 1)
            record = next(item for item in info.files if item["path"] == "mods/a.jar")
            self.assertEqual(record["sha1"], digest(payload)[0])
            self.assertEqual(record["sha256"], digest(payload)[1])
            self.assertEqual(record["size"], len(payload))
            self.assertFalse(record["carry"])

            fake = FakeInstaller()
            result = import_pack(
                pack, target, "Imported", isolated=True, installer=fake
            )
            self.assertEqual(fake.calls, ["Imported"])
            self.assertEqual(
                (target / "versions" / "Imported" / "mods" / "a.jar").read_bytes(),
                payload,
            )
            self.assertEqual(
                (target / "versions" / "Imported" / "config" / "x.txt").read_text(
                    encoding="utf-8"
                ),
                "hello",
            )
            self.assertGreater(result.imported_files, 0)

    def test_full_offline_skips_installer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            target = root / "target"
            version_dir = make_version(game)
            (version_dir / "mods").mkdir()
            (version_dir / "mods" / "a.jar").write_bytes(b"a")
            pack = root / "full.dklpack"
            export_pack(
                game,
                "Test",
                pack,
                options=PackOptions(offline=OFFLINE_FULL),
            )
            info = inspect_pack(pack)
            self.assertTrue(info.is_full_offline)
            self.assertEqual(info.runtime_files, 2)
            self.assertTrue(
                any(item["path"] == "versions/Test/Test.jar" for item in info.files)
            )

            fake = FakeInstaller()
            result = import_pack(
                pack, target, "Offline", isolated=True, installer=fake
            )
            self.assertEqual(fake.calls, [])
            self.assertEqual(result.runtime_files, 2)
            version_root = target / "versions" / "Offline"
            self.assertEqual((version_root / "Offline.jar").read_bytes(), b"client-jar")
            version_json = json.loads(
                (version_root / "Offline.json").read_text(encoding="utf-8")
            )
            self.assertEqual(version_json["jar"], "Offline")
            self.assertEqual(version_json["id"], "Offline")

    def test_incremental_uses_base_and_omits_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            version_dir = make_version(game)
            (version_dir / "mods").mkdir()
            (version_dir / "mods" / "keep.jar").write_bytes(b"keep")
            (version_dir / "mods" / "change.jar").write_bytes(b"old")
            (version_dir / "mods" / "delete.jar").write_bytes(b"delete")
            base = root / "base.dklpack"
            export_pack(game, "Test", base, name="Base")
            base_info = inspect_pack(base)

            (version_dir / "mods" / "keep.jar").write_bytes(b"keep")
            (version_dir / "mods" / "change.jar").write_bytes(b"new")
            (version_dir / "mods" / "delete.jar").unlink()
            (version_dir / "mods" / "add.jar").write_bytes(b"add")

            inc = root / "inc.dklpack"
            export_pack(game, "Test", inc, name="Inc", base_pack=base)
            info = inspect_pack(inc)
            self.assertTrue(info.requires_base)
            self.assertEqual(info.base["name"], "base.dklpack")
            carry = {
                item["path"]
                for item in info.files
                if item.get("carry")
            }
            self.assertIn("mods/keep.jar", carry)
            self.assertNotIn("mods/change.jar", carry)
            self.assertNotIn("mods/delete.jar", {item["path"] for item in info.files})
            self.assertGreater(len(base_info.files), 0)
            with zipfile.ZipFile(inc) as zf:
                names = set(zf.namelist())
            self.assertNotIn("mods/keep.jar", names)
            self.assertIn("mods/change.jar", names)

            target = root / "target"
            result = import_pack(
                inc, target, "IncImport", isolated=True, installer=FakeInstaller()
            )
            self.assertGreaterEqual(result.cache_files, 0)
            mods = target / "versions" / "IncImport" / "mods"
            self.assertEqual((mods / "keep.jar").read_bytes(), b"keep")
            self.assertEqual((mods / "change.jar").read_bytes(), b"new")
            self.assertEqual((mods / "add.jar").read_bytes(), b"add")
            self.assertFalse((mods / "delete.jar").exists())

    def test_incremental_requires_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            version_dir = make_version(game)
            (version_dir / "mods").mkdir()
            (version_dir / "mods" / "a.jar").write_bytes(b"a")
            base = root / "base.dklpack"
            export_pack(game, "Test", base)
            (version_dir / "mods" / "a.jar").write_bytes(b"b")
            inc = root / "inc.dklpack"
            export_pack(game, "Test", inc, base_pack=base)
            base.unlink()
            with self.assertRaises(PackError):
                import_pack(
                    inc, root / "target", "X", installer=FakeInstaller()
                )

    def test_incremental_rejects_output_same_as_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            version_dir = make_version(game)
            (version_dir / "mods").mkdir()
            (version_dir / "mods" / "a.jar").write_bytes(b"a")
            base = root / "base.dklpack"
            export_pack(game, "Test", base)
            original = base.read_bytes()
            with self.assertRaises(PackError):
                export_pack(game, "Test", base, base_pack=base)
            self.assertEqual(base.read_bytes(), original)
            self.assertFalse(inspect_pack(base).requires_base)

    def test_incremental_rejects_incremental_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            version_dir = make_version(game)
            (version_dir / "mods").mkdir()
            (version_dir / "mods" / "a.jar").write_bytes(b"a")
            base = root / "base.dklpack"
            export_pack(game, "Test", base)
            (version_dir / "mods" / "b.jar").write_bytes(b"b")
            inc = root / "inc.dklpack"
            export_pack(game, "Test", inc, base_pack=base)
            with self.assertRaises(PackError):
                export_pack(game, "Test", root / "inc2.dklpack", base_pack=inc)
            self.assertFalse((root / "inc2.dklpack").exists())

    def test_resume_replaces_same_size_corrupt_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            target = root / "target"
            version_dir = make_version(game)
            (version_dir / "mods").mkdir()
            (version_dir / "mods" / "a.jar").write_bytes(b"AAAA")
            pack = root / "base.dklpack"
            export_pack(game, "Test", pack)

            existing = target / "versions" / "Imported" / "mods"
            existing.mkdir(parents=True)
            (existing / "a.jar").write_bytes(b"BBBB")  # 同大小，内容不同

            result = import_pack(
                pack,
                target,
                "Imported",
                resume=True,
                isolated=True,
                installer=FakeInstaller(),
            )
            self.assertEqual((existing / "a.jar").read_bytes(), b"AAAA")
            self.assertGreaterEqual(result.imported_files, 1)

    def test_resume_skips_matching_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            target = root / "target"
            version_dir = make_version(game)
            (version_dir / "mods").mkdir()
            (version_dir / "mods" / "a.jar").write_bytes(b"AAAA")
            pack = root / "base.dklpack"
            export_pack(game, "Test", pack)

            existing = target / "versions" / "Imported" / "mods"
            existing.mkdir(parents=True)
            (existing / "a.jar").write_bytes(b"AAAA")

            result = import_pack(
                pack,
                target,
                "Imported",
                resume=True,
                isolated=True,
                installer=FakeInstaller(),
            )
            self.assertEqual((existing / "a.jar").read_bytes(), b"AAAA")
            self.assertEqual(result.imported_files, 0)
            self.assertEqual(result.skipped_files, 1)

    def test_tampered_index_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            version_dir = make_version(game)
            (version_dir / "mods").mkdir()
            (version_dir / "mods" / "a.jar").write_bytes(b"a")
            pack = root / "base.dklpack"
            export_pack(game, "Test", pack)
            broken = root / "broken.dklpack"
            with zipfile.ZipFile(pack) as src, zipfile.ZipFile(
                broken, "w", zipfile.ZIP_DEFLATED
            ) as dst:
                for item in src.infolist():
                    data = src.read(item)
                    if item.filename == "files.json":
                        data = data.replace(b"mods/a.jar", b"mods/b.jar")
                    dst.writestr(item, data)
            with self.assertRaises(PackError):
                inspect_pack(broken)

    def test_full_offline_blocks_missing_client_jar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            version_dir = make_version(game)
            (version_dir / "mods").mkdir()
            (version_dir / "mods" / "a.jar").write_bytes(b"a")
            (version_dir / "Test.jar").unlink()
            pack = root / "full.dklpack"
            with self.assertRaises(PackIncompleteError) as ctx:
                export_pack(
                    game,
                    "Test",
                    pack,
                    options=PackOptions(offline=OFFLINE_FULL),
                )
            report = ctx.exception.report
            self.assertEqual(report.missing_counts(), {"client_jar": 1})
            self.assertIn("客户端 jar 1 个", str(ctx.exception))
            self.assertFalse(pack.exists())

    def test_full_offline_blocks_missing_asset_object(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            version_dir = make_version(game)
            (version_dir / "mods").mkdir()
            (version_dir / "mods" / "a.jar").write_bytes(b"a")
            digest = "ab" * 20
            (game / "assets" / "indexes" / "test-assets.json").write_text(
                json.dumps({"objects": {"missing": {"hash": digest}}}),
                encoding="utf-8",
            )
            pack = root / "full.dklpack"
            with self.assertRaises(PackIncompleteError) as ctx:
                export_pack(
                    game,
                    "Test",
                    pack,
                    options=PackOptions(offline=OFFLINE_FULL),
                )
            self.assertEqual(
                ctx.exception.report.missing_counts(), {"asset_object": 1}
            )
            self.assertIn("资源文件 1 个", str(ctx.exception))
            self.assertFalse(pack.exists())

    def test_full_offline_blocks_unusable_asset_index(self) -> None:
        cases = {
            "损坏 JSON": "{not json",
            "顶层不是对象": "[]",
            "缺少 objects": json.dumps({"virtual": True}),
            "objects 不是对象": json.dumps({"objects": []}),
            "条目不是对象": json.dumps({"objects": {"x": "bad"}}),
            "哈希无效": json.dumps({"objects": {"x": {"hash": "nope"}}}),
        }
        for label, content in cases.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                game = root / "game"
                version_dir = make_version(game)
                (version_dir / "mods").mkdir()
                (version_dir / "mods" / "a.jar").write_bytes(b"a")
                (game / "assets" / "indexes" / "test-assets.json").write_text(
                    content, encoding="utf-8"
                )
                resolved = resolve_version(game, "Test")
                report = check_runtime_files(game, resolved)
                self.assertFalse(report.complete)
                self.assertEqual(
                    report.missing_counts(), {"asset_index": 1}, label
                )
                self.assertIn(
                    "资源索引损坏",
                    check_installation(game, resolved, check_assets=True),
                    label,
                )

                pack = root / "full.dklpack"
                with self.assertRaises(PackIncompleteError) as ctx:
                    export_pack(
                        game,
                        "Test",
                        pack,
                        options=PackOptions(offline=OFFLINE_FULL),
                    )
                self.assertEqual(
                    ctx.exception.report.missing_counts(), {"asset_index": 1}
                )
                self.assertFalse(pack.exists())

    def test_full_offline_blocks_missing_library(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            version_dir = make_version(game)
            data = json.loads(
                (version_dir / "Test.json").read_text(encoding="utf-8")
            )
            data["libraries"] = [
                {
                    "name": "org.example:demo:1.0",
                    "downloads": {
                        "artifact": {
                            "path": "org/example/demo/1.0/demo-1.0.jar",
                            "sha1": "0" * 40,
                            "size": 10,
                        }
                    },
                }
            ]
            (version_dir / "Test.json").write_text(
                json.dumps(data), encoding="utf-8"
            )
            (version_dir / "mods").mkdir()
            (version_dir / "mods" / "a.jar").write_bytes(b"a")
            pack = root / "full.dklpack"
            with self.assertRaises(PackIncompleteError) as ctx:
                export_pack(
                    game,
                    "Test",
                    pack,
                    options=PackOptions(offline=OFFLINE_FULL),
                )
            self.assertIn("library", ctx.exception.report.missing_counts())

    def test_runtime_check_reports_complete_and_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            version_dir = make_version(game)
            (version_dir / "mods").mkdir()
            (version_dir / "mods" / "a.jar").write_bytes(b"a")
            resolved = resolve_version(game, "Test")
            report = check_runtime_files(game, resolved)
            self.assertTrue(report.complete)
            self.assertEqual(report.total, len(report.present))
            self.assertIn("齐全", report.summary())

            digest = "cd" * 20
            (game / "assets" / "indexes" / "test-assets.json").write_text(
                json.dumps(
                    {
                        "objects": {
                            "ok": {"hash": digest},
                            "missing": {"hash": "ef" * 20},
                        }
                    }
                ),
                encoding="utf-8",
            )
            (game / "assets" / "objects" / digest[:2]).mkdir(
                parents=True, exist_ok=True
            )
            (game / "assets" / "objects" / digest[:2] / digest).write_bytes(
                b"asset"
            )
            report = check_runtime_files(game, resolved)
            self.assertFalse(report.complete)
            self.assertEqual(report.missing_counts(), {"asset_object": 1})
            self.assertTrue(
                any("ef" in line for line in report.detail_lines())
            )

    def test_full_offline_marks_runtime_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            version_dir = make_version(game)
            (version_dir / "mods").mkdir()
            (version_dir / "mods" / "a.jar").write_bytes(b"a")
            digest = "12" * 20
            (game / "assets" / "indexes" / "test-assets.json").write_text(
                json.dumps({"objects": {"ok": {"hash": digest}}}),
                encoding="utf-8",
            )
            (game / "assets" / "objects" / digest[:2]).mkdir(
                parents=True, exist_ok=True
            )
            (game / "assets" / "objects" / digest[:2] / digest).write_bytes(
                b"asset"
            )
            pack = root / "full.dklpack"
            export_pack(
                game,
                "Test",
                pack,
                options=PackOptions(offline=OFFLINE_FULL),
            )
            info = inspect_pack(pack)
            self.assertTrue(info.manifest.get("runtime_checked"))
            self.assertTrue(info.is_full_offline)

    def test_v1_pack_still_imports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pack = root / "old.dklpack"
            version_json = {
                "id": "Old",
                "type": "release",
                "jar": "Old",
            }
            manifest = {
                "format": "dklpack",
                "format_version": 1,
                "name": "Old",
                "version_id": "Old",
                "minecraft_version": "1.20.1",
                "total_files": 2,
                "total_bytes": 4,
            }
            with zipfile.ZipFile(pack, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("manifest.json", json.dumps(manifest))
                zf.writestr("version/version.json", json.dumps(version_json))
                zf.writestr("mods/legacy.jar", b"legacy")
            info = inspect_pack(pack)
            self.assertEqual(info.format_version, 1)
            self.assertEqual(info.files, [])
            target = root / "target"
            import_pack(pack, target, "OldImport", installer=FakeInstaller())
            self.assertEqual(
                (target / "versions" / "OldImport" / "mods" / "legacy.jar").read_bytes(),
                b"legacy",
            )


if __name__ == "__main__":
    unittest.main()
