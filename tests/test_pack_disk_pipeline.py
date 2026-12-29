"""整合包导出/导入的磁盘自适应、哈希复用与空间检查测试。"""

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

from darkitten import hash_cache, packs  # noqa: E402
from darkitten.packs import PackError, export_pack, import_pack  # noqa: E402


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
    (version_dir / "mods").mkdir()
    (version_dir / "mods" / "a.jar").write_bytes(b"mod-payload" * 100)
    return version_dir


class PackDiskPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        hash_cache.configure(self.root / "hashes.json")
        hash_cache.clear()

    def tearDown(self) -> None:
        hash_cache.configure(None)
        self._tmp.cleanup()

    def test_second_export_reuses_hash_cache(self) -> None:
        game = self.root / "game"
        make_version(game)
        first = self.root / "first.dklpack"
        second = self.root / "second.dklpack"
        with mock.patch.object(packs.disk_tune, "plan_hash_workers", return_value=2):
            export_pack(game, "Test", first)
            with mock.patch.object(
                packs, "_hash_file", side_effect=AssertionError("不应重新读取")
            ):
                export_pack(game, "Test", second)
        self.assertTrue(second.is_file())

    def test_export_logs_stage_timings(self) -> None:
        game = self.root / "game"
        make_version(game)
        lines: list[str] = []
        with mock.patch.object(packs.disk_tune, "plan_hash_workers", return_value=2):
            export_pack(
                game,
                "Test",
                self.root / "pack.dklpack",
                log_cb=lines.append,
            )
        text = "\n".join(lines)
        self.assertIn("DKL 整合包导出阶段耗时", text)
        self.assertIn("扫描文件", text)
        self.assertIn("校验文件", text)
        self.assertIn("写入压缩包", text)

    def test_compressed_files_are_stored_without_recompression(self) -> None:
        game = self.root / "game"
        version_dir = make_version(game)
        (version_dir / "config").mkdir()
        (version_dir / "config" / "notes.txt").write_text(
            "plain text " * 200, encoding="utf-8"
        )
        pack = self.root / "pack.dklpack"
        with mock.patch.object(packs.disk_tune, "plan_hash_workers", return_value=2):
            export_pack(game, "Test", pack)
        with zipfile.ZipFile(pack) as zf:
            mod = zf.getinfo("mods/a.jar")
            note = zf.getinfo("config/notes.txt")
        self.assertEqual(mod.compress_type, zipfile.ZIP_STORED)
        self.assertEqual(note.compress_type, zipfile.ZIP_DEFLATED)

    def test_import_rejects_when_disk_is_full(self) -> None:
        game = self.root / "game"
        make_version(game)
        pack = self.root / "pack.dklpack"
        with mock.patch.object(packs.disk_tune, "plan_hash_workers", return_value=2):
            export_pack(game, "Test", pack)
        target = self.root / "target"
        error = packs.disk_tune.DiskSpaceError(
            "导入整合包失败：磁盘空间不足：需要约 2.0 GB，目标磁盘只剩 1.0 GB。"
        )
        with mock.patch.object(packs.disk_tune, "require_space", side_effect=error):
            with self.assertRaises(PackError) as ctx:
                import_pack(pack, target, "Imported")
        self.assertIn("磁盘空间不足", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
