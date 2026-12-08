"""启动器自检自愈（self_heal）的单元测试，不触碰真实用户目录。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import self_heal  # noqa: E402


class HealConfigTests(unittest.TestCase):
    def test_valid_config_is_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text('{"theme": "dark"}', encoding="utf-8")
            self.assertEqual(self_heal.heal_config(path), [])
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8"))["theme"], "dark"
            )

    def test_broken_config_is_backed_up_and_restored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text('{"theme": ', encoding="utf-8")
            backup = Path(tmp) / "config.json.bak"
            backup.write_text('{"theme": "light"}', encoding="utf-8")

            actions = self_heal.heal_config(path)

            self.assertTrue(any("已保留" in item for item in actions))
            self.assertTrue(any("恢复" in item for item in actions))
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8"))["theme"], "light"
            )
            broken = list(Path(tmp).glob("config.json.broken-*"))
            self.assertEqual(len(broken), 1)

    def test_broken_config_without_backup_is_kept_aside(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text("not-json", encoding="utf-8")
            actions = self_heal.heal_config(path)
            self.assertEqual(len(actions), 1)
            self.assertFalse(path.exists())


class HealCacheTests(unittest.TestCase):
    def test_only_known_cache_is_repaired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            bad = cache / "version_manifest_v2.json"
            bad.write_text("{oops", encoding="utf-8")
            good = cache / "source_health.json"
            good.write_text("{}", encoding="utf-8")
            other = cache / "notes.txt"
            other.write_text("keep me", encoding="utf-8")

            actions = self_heal.heal_cache(cache)

            self.assertEqual(len(actions), 1)
            self.assertFalse(bad.exists())
            self.assertTrue(good.exists())
            self.assertTrue(other.exists())
            self.assertEqual(
                len(list(cache.glob("version_manifest_v2.json.broken-*"))), 1
            )

    def test_missing_cache_directory_is_fine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                self_heal.heal_cache(Path(tmp) / "missing"), []
            )


class CheckTests(unittest.TestCase):
    def test_log_dir_writable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self_heal.check_log_dir(Path(tmp) / "logs"), [])
            self.assertTrue((Path(tmp) / "logs").is_dir())

    def test_low_disk_warning(self) -> None:
        usage = mock.Mock()
        usage.free = 100 * 1024 * 1024
        with mock.patch.object(self_heal.shutil, "disk_usage", return_value=usage):
            warnings = self_heal.check_disk(Path(tempfile.gettempdir()))
        self.assertEqual(len(warnings), 1)
        self.assertIn("磁盘剩余", warnings[0])

    def test_enough_disk_has_no_warning(self) -> None:
        usage = mock.Mock()
        usage.free = 10 * 1024 * 1024 * 1024
        with mock.patch.object(self_heal.shutil, "disk_usage", return_value=usage):
            self.assertEqual(self_heal.check_disk(), [])


class StartupHealTests(unittest.TestCase):
    def test_report_and_log_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            config_path.write_text("{bad", encoding="utf-8")
            cache_dir = root / "cache"
            cache_dir.mkdir()
            (cache_dir / "source_health.json").write_text("{bad", encoding="utf-8")
            log_dir = root / "logs"

            report = self_heal.run_startup_heal(
                app_dir=root,
                config_path=config_path,
                cache_dir=cache_dir,
                log_dir=log_dir,
            )

            self.assertTrue(report.changed)
            self.assertIn("启动自检", self_heal.short_text(report))
            log_text = (log_dir / "self-heal.log").read_text(encoding="utf-8")
            self.assertIn("修复：", log_text)

    def test_empty_report_has_no_text(self) -> None:
        self.assertEqual(self_heal.short_text(self_heal.HealReport()), "")


if __name__ == "__main__":
    unittest.main()
