"""启动器全局备份扫描、还原与删除的单元测试（不启动界面）。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import backups, snapshots  # noqa: E402
from darkitten.mod_repair import RepairAction, apply_repair  # noqa: E402


class _Config:
    def __init__(self, root: Path, version_id: str = "1.20.1") -> None:
        self.game_path = root
        self.version_isolation = True
        self._version_id = version_id

    def version_game_path(self, version_id: str) -> Path:
        return self.game_path / "versions" / (version_id or self._version_id)


def _server(root: Path) -> SimpleNamespace:
    return SimpleNamespace(
        name="测试服",
        folder="test",
        path=root,
        addon_dir_name="plugins",
        addon_label="插件",
    )


class BackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.config = _Config(self.root)
        self.game_dir = self.config.version_game_path("1.20.1")
        (self.game_dir / "saves" / "世界").mkdir(parents=True)
        (self.game_dir / "saves" / "世界" / "level.dat").write_bytes(b"level")
        (self.game_dir / "config").mkdir(parents=True)
        (self.game_dir / "config" / "a.toml").write_text("a=1", encoding="utf-8")

    def tearDown(self) -> None:
        self._temp.cleanup()

    # ------------------------------------------------------------------
    def test_scan_all_backup_kinds(self) -> None:
        snapshots.create_snapshot(self.game_dir, "1.20.1", note="测试")

        opt = self.game_dir / ".dkl-optimize"
        opt.mkdir()
        (opt / "state.json").write_text(
            json.dumps({"active": True, "created_at": 1700000000}),
            encoding="utf-8",
        )
        restored = opt / "restored" / "20260101-000000" / "mods"
        restored.mkdir(parents=True)
        (restored / "opt.jar").write_bytes(b"opt")

        mods = self.game_dir / "mods"
        mods.mkdir()
        bad = mods / "bad.jar"
        bad.write_bytes(b"bad")
        apply_repair(mods, [RepairAction(bad, "冲突")])

        ai = self.game_dir / ".dkl-mod-backups" / "ai-20260101-000000"
        ai.mkdir(parents=True)
        (ai / "ai.jar").write_bytes(b"ai")

        upd = mods / ".dkl-meta" / "backups" / "mods" / "20260101-000000"
        upd.mkdir(parents=True)
        (upd / "old.jar").write_bytes(b"old")

        world_bak = self.game_dir / "saves" / "世界.bak-20260101-000000"
        world_bak.mkdir()
        (world_bak / "level.dat").write_bytes(b"old-level")

        server_root = self.root / "server"
        (server_root / "plugins").mkdir(parents=True)
        health = server_root / ".dkl-server-backups" / "20260101-000000"
        health.mkdir(parents=True)
        (health / "dup.jar").write_bytes(b"dup")
        sai = server_root / ".dkl-server-backups" / "ai-20260101-000000"
        sai.mkdir(parents=True)
        (sai / "sbad.jar").write_bytes(b"sbad")
        aupd = (
            server_root
            / "plugins"
            / ".dkl-meta"
            / "backups"
            / "addons"
            / "20260101-000000"
        )
        aupd.mkdir(parents=True)
        (aupd / "oldp.jar").write_bytes(b"oldp")

        entries = backups.scan_backups(
            self.config,
            ["1.20.1"],
            servers=[_server(server_root)],
            include_launcher=False,
        )
        kinds = {entry.kind for entry in entries}
        self.assertIn("snapshot", kinds)
        self.assertIn("optimize", kinds)
        self.assertIn("optimize_restored", kinds)
        self.assertIn("mod_repair", kinds)
        self.assertIn("ai_game", kinds)
        self.assertIn("mod_update", kinds)
        self.assertIn("world_import", kinds)
        self.assertIn("server_health", kinds)
        self.assertIn("ai_server", kinds)
        self.assertIn("addon_update", kinds)
        count, total = backups.summarize(entries)
        self.assertEqual(count, len(entries))
        self.assertGreater(total, 0)
        for entry in entries:
            self.assertGreater(entry.size_bytes, 0)
            self.assertTrue(entry.created_text)

    def test_restore_ai_files_keeps_conflicts(self) -> None:
        ai = self.game_dir / ".dkl-mod-backups" / "ai-20260101-000000"
        ai.mkdir(parents=True)
        (ai / "bad.jar").write_bytes(b"old")
        (self.game_dir / "mods").mkdir()
        target = self.game_dir / "mods" / "bad.jar"
        target.write_bytes(b"new")

        entry = backups.BackupEntry(
            kind="ai_game",
            path=ai,
            title="AI",
            target="版本 1.20.1",
            created_at=0,
            target_dir=self.game_dir / "mods",
        )
        message = backups.restore_entry(entry)
        self.assertIn("已还原 1 个文件", message)
        self.assertEqual(target.read_bytes(), b"old")
        conflict = list(ai.glob("conflicts-*/bad.jar"))
        self.assertEqual(len(conflict), 1)
        self.assertEqual(conflict[0].read_bytes(), b"new")
        self.assertIn("conflicts", message)

    def test_restore_optimized_mods_moves_back(self) -> None:
        stamp = self.game_dir / ".dkl-optimize" / "restored" / "20260101-000000"
        source = stamp / "mods" / "opt.jar"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"opt")
        (self.game_dir / "mods").mkdir()

        entry = backups.BackupEntry(
            kind="optimize_restored",
            path=stamp,
            title="残留",
            target="版本 1.20.1",
            created_at=0,
            game_dir=self.game_dir,
        )
        message = backups.restore_entry(entry)
        self.assertIn("已移回 1 个文件", message)
        self.assertEqual((self.game_dir / "mods" / "opt.jar").read_bytes(), b"opt")

    def test_restore_mod_repair(self) -> None:
        mods = self.game_dir / "mods"
        mods.mkdir()
        bad = mods / "conflict.jar"
        bad.write_bytes(b"jar")
        backup = apply_repair(mods, [RepairAction(bad, "测试")])
        entries = backups.scan_backups(
            self.config, ["1.20.1"], servers=[], include_launcher=False
        )
        repair_entries = [e for e in entries if e.kind == "mod_repair"]
        self.assertEqual(len(repair_entries), 1)
        message = backups.restore_entry(repair_entries[0])
        self.assertIn("已还原 1 个文件", message)
        self.assertTrue(bad.is_file())
        self.assertFalse((backup.directory / "conflict.jar").exists())

    def test_restore_world_backup_recycles_existing(self) -> None:
        saves = self.game_dir / "saves"
        current = saves / "世界"
        self.assertTrue(current.is_dir())
        bak = saves / "世界.bak-20260101-000000"
        bak.mkdir()
        (bak / "level.dat").write_bytes(b"old")
        trash = self.root / "trash"
        trash.mkdir()

        def fake_recycle(path: Path) -> None:
            path.rename(trash / path.name)

        entry = backups.BackupEntry(
            kind="world_import",
            path=bak,
            title="世界导入",
            target="版本 1.20.1",
            created_at=0,
            payload={"target_path": current},
        )
        with mock.patch("darkitten.backups.recycle_path", side_effect=fake_recycle):
            message = backups.restore_entry(entry)
        self.assertIn("已恢复到 世界", message)
        self.assertEqual((current / "level.dat").read_bytes(), b"old")
        self.assertTrue((trash / "世界").is_dir())

    def test_delete_entries_uses_recycle(self) -> None:
        first = self.game_dir / ".dkl-mod-backups" / "ai-20260101-000000"
        first.mkdir(parents=True)
        (first / "a.jar").write_bytes(b"a")
        second = self.game_dir / ".dkl-mod-backups" / "ai-20260102-000000"
        second.mkdir(parents=True)
        (second / "b.jar").write_bytes(b"b")
        entries = [
            backups.BackupEntry(
                kind="ai_game",
                path=first,
                title="A",
                target="x",
                created_at=0,
            ),
            backups.BackupEntry(
                kind="ai_game",
                path=second,
                title="B",
                target="x",
                created_at=0,
            ),
        ]
        recycled: list[Path] = []

        def fake_recycle(path: Path) -> None:
            recycled.append(Path(path))
            Path(path).rename(self.root / Path(path).name)

        deleted, errors = backups.delete_entries(entries, recycle=fake_recycle)
        self.assertEqual(deleted, 2)
        self.assertEqual(errors, [])
        self.assertEqual(len(recycled), 2)
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())

    def test_delete_entry_reports_when_path_survives(self) -> None:
        folder = self.game_dir / ".dkl-mod-backups" / "stuck"
        folder.mkdir(parents=True)
        entry = backups.BackupEntry(
            kind="ai_game",
            path=folder,
            title="卡住的备份",
            target="x",
            created_at=0,
        )
        with self.assertRaises(backups.BackupError):
            backups.delete_entry(entry, recycle=lambda _path: None)
        self.assertTrue(folder.exists())

    def test_scan_launcher_backup(self) -> None:
        app_dir = self.root / "app"
        update = app_dir / "updates" / "backup-1.0.0-20260101-000000" / "darkitten"
        update.mkdir(parents=True)
        (update / "config.py").write_bytes(b"code")
        with mock.patch("darkitten.config.APP_DIR", app_dir):
            entries = backups.scan_backups(
                None, [], servers=[], include_launcher=True
            )
        launcher = [entry for entry in entries if entry.kind == "launcher_update"]
        self.assertEqual(len(launcher), 1)
        self.assertEqual(launcher[0].created_at > 0, True)
        self.assertEqual(launcher[0].files, 1)

    def test_scan_without_stats_skips_sizes(self) -> None:
        snapshots.create_snapshot(self.game_dir, "1.20.1")
        entries = backups.scan_backups(
            self.config,
            ["1.20.1"],
            servers=[],
            include_launcher=False,
            with_stats=False,
        )
        self.assertTrue(entries)
        self.assertTrue(all(entry.size_bytes == 0 for entry in entries))


if __name__ == "__main__":
    unittest.main()
