"""Mod 跨版本复制与按版本保存的 Mod 配置测试。"""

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

from PySide6.QtWidgets import QApplication  # noqa: E402

from darkitten import config as config_mod  # noqa: E402
from darkitten.config import Config  # noqa: E402
from darkitten.mods import (  # noqa: E402
    copy_mod_file,
    list_mods,
    load_mod_meta,
    mod_base_name,
    mod_meta_icon_path,
    toggle_mod,
    write_mod_meta,
)
from darkitten.ui.pages import mods as mods_page  # noqa: E402

APP = QApplication.instance() or QApplication([])


class ModBaseNameTests(unittest.TestCase):
    def test_plain_jar_unchanged(self):
        self.assertEqual(mod_base_name("sodium.jar"), "sodium.jar")

    def test_disabled_suffix_removed(self):
        self.assertEqual(mod_base_name("sodium.jar.disabled"), "sodium.jar")

    def test_uppercase_suffix_removed(self):
        self.assertEqual(mod_base_name("sodium.JAR.Disabled"), "sodium.JAR")


class CopyModFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = self.root / "src"
        self.dest = self.root / "dest"
        self.src.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_copies_enabled_file(self):
        source = self.src / "alpha.jar"
        source.write_bytes(b"PK\x03\x04alpha")
        target = copy_mod_file(source, self.dest)
        self.assertEqual(target, self.dest / "alpha.jar")
        self.assertEqual(target.read_bytes(), b"PK\x03\x04alpha")

    def test_preserves_disabled_state(self):
        source = self.src / "beta.jar.disabled"
        source.write_bytes(b"PK\x03\x04beta")
        target = copy_mod_file(source, self.dest)
        self.assertEqual(target.name, "beta.jar.disabled")
        self.assertFalse(next(m for m in list_mods(self.dest)).enabled)

    def test_copies_metadata_and_icon(self):
        source = self.src / "gem.jar"
        source.write_bytes(b"PK\x03\x04gem")
        write_mod_meta(
            self.src,
            "gem.jar",
            {"intro": "会发光的宝石", "source": "modrinth"},
            b"\x89PNG-fake",
        )
        copy_mod_file(source, self.dest)
        meta = load_mod_meta(self.dest, "gem.jar")
        self.assertEqual(meta["intro"], "会发光的宝石")
        self.assertEqual(meta["source"], "modrinth")
        self.assertEqual(
            mod_meta_icon_path(self.dest, "gem.jar").read_bytes(), b"\x89PNG-fake"
        )

    def test_never_overwrites_existing_file(self):
        source = self.src / "alpha.jar"
        source.write_bytes(b"new")
        self.dest.mkdir()
        existing = self.dest / "alpha.jar"
        existing.write_bytes(b"old")
        with self.assertRaises(FileExistsError):
            copy_mod_file(source, self.dest)
        self.assertEqual(existing.read_bytes(), b"old")

    def test_rejects_non_mod_files(self):
        source = self.src / "notes.txt"
        source.write_bytes(b"hello")
        with self.assertRaises(ValueError):
            copy_mod_file(source, self.dest)

    def test_missing_source_raises(self):
        with self.assertRaises(FileNotFoundError):
            copy_mod_file(self.src / "ghost.jar", self.dest)


class ConfigPresetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _load_with(self, payload: dict) -> Config:
        self.path.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        with mock.patch.object(config_mod, "CONFIG_PATH", self.path):
            return Config.load()

    def test_normalizes_preset_entries(self):
        cfg = self._load_with(
            {
                "version_mod_presets": {
                    "1.21.4": [
                        {
                            "name": "  战斗  ",
                            "mods": ["alpha.jar", " alpha.jar ", "", "beta.jar"],
                        },
                        {"name": "", "mods": ["x.jar"]},
                        {"name": "坏数据", "mods": "alpha.jar"},
                        "not-a-dict",
                    ],
                    "   ": [{"name": "没有版本", "mods": []}],
                }
            }
        )
        self.assertEqual(
            cfg.version_mod_presets,
            {"1.21.4": [{"name": "战斗", "mods": ["alpha.jar", "beta.jar"]}]},
        )

    def test_truncates_long_preset_name(self):
        cfg = self._load_with(
            {
                "version_mod_presets": {
                    "1.21.4": [{"name": "x" * 40, "mods": []}]
                }
            }
        )
        self.assertEqual(
            len(cfg.version_mod_presets["1.21.4"][0]["name"]), 24
        )

    def test_wrong_top_level_type_becomes_empty(self):
        cfg = self._load_with({"version_mod_presets": ["nope"]})
        self.assertEqual(cfg.version_mod_presets, {})

    def test_save_and_load_round_trip(self):
        with mock.patch.object(config_mod, "CONFIG_PATH", self.path):
            cfg = Config()
            cfg.version_mod_presets = {
                "1.21.4": [{"name": "生存", "mods": ["alpha.jar", "beta.jar"]}]
            }
            cfg.save()
            loaded = Config.load()
        self.assertEqual(loaded.version_mod_presets, cfg.version_mod_presets)


class _FakeConfig:
    def __init__(self, mods_dir: Path) -> None:
        self.mods_dir = Path(mods_dir)
        self.version_mod_presets: dict[str, list[dict]] = {}
        self.save_count = 0

    def mods_path(self, _version: str) -> Path:
        return self.mods_dir

    def save(self) -> None:
        self.save_count += 1


class _FakeMain:
    game_running = False
    _running_version = ""
    selected_version = "1.21.4"

    def __init__(self, config: _FakeConfig) -> None:
        self.config = config
        self.toasts: list[tuple[str, str]] = []

    def toast(self, text: str, kind: str = "info") -> None:
        self.toasts.append((text, kind))


class PresetPageTests(unittest.TestCase):
    """直接调用页面方法，跳过完整的 Qt 页面构建。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.mods_dir = Path(self.tmp.name)
        for name in ("alpha.jar", "beta.jar.disabled", "gamma.jar"):
            (self.mods_dir / name).write_bytes(b"PK\x03\x04dummy")
        self.config = _FakeConfig(self.mods_dir)
        self.main = _FakeMain(self.config)
        self.page = mods_page.ModsPage.__new__(mods_page.ModsPage)
        self.page.main = self.main
        self.page._mods = list_mods(self.mods_dir)
        self.page._active_preset = ""
        self.page._updates = {}
        self.page._preset_syncing = False
        self.page.refresh_mods = lambda: setattr(
            self.page, "_mods", list_mods(self.mods_dir)
        )
        self.page._check_health = lambda auto=False: None
        self.page._reload_presets = lambda select=None: None

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _enabled(self) -> set[str]:
        return {
            mod_base_name(mod.filename)
            for mod in list_mods(self.mods_dir)
            if mod.enabled
        }

    def test_presets_read_scoped_by_version(self):
        self.config.version_mod_presets = {
            "1.21.4": [{"name": "生存", "mods": ["alpha.jar"]}],
            "1.20.1": [{"name": "其它版本", "mods": []}],
        }
        self.assertEqual(
            [item["name"] for item in self.page._presets()], ["生存"]
        )

    def test_store_presets_writes_and_removes(self):
        self.page._store_presets([{"name": "生存", "mods": []}], select="生存")
        self.assertEqual(
            self.config.version_mod_presets["1.21.4"],
            [{"name": "生存", "mods": []}],
        )
        self.page._store_presets([])
        self.assertNotIn("1.21.4", self.config.version_mod_presets)
        self.assertEqual(self.config.save_count, 2)

    def test_enabled_base_names_includes_disabled_suffix_base(self):
        self.assertEqual(self.page._enabled_base_names(), ["alpha.jar", "gamma.jar"])

    def test_apply_enables_saved_and_disables_others(self):
        self.config.version_mod_presets = {
            "1.21.4": [{"name": "生存", "mods": ["alpha.jar", "beta.jar"]}]
        }
        self.page._apply_preset("生存")
        self.assertEqual(self._enabled(), {"alpha.jar", "beta.jar"})
        self.assertEqual(self.page._active_preset, "生存")
        self.assertEqual(self.main.toasts[-1][1], "success")

    def test_apply_switches_back_to_other_preset(self):
        self.config.version_mod_presets = {
            "1.21.4": [
                {"name": "生存", "mods": ["alpha.jar", "beta.jar"]},
                {"name": "纯净", "mods": ["gamma.jar"]},
            ]
        }
        self.page._apply_preset("生存")
        self.page._apply_preset("纯净")
        self.assertEqual(self._enabled(), {"gamma.jar"})

    def test_apply_reports_missing_mods(self):
        self.config.version_mod_presets = {
            "1.21.4": [{"name": "缺件", "mods": ["alpha.jar", "ghost.jar"]}]
        }
        self.page._apply_preset("缺件")
        message = self.main.toasts[-1][0]
        self.assertIn("不在当前版本", message)
        self.assertEqual(self._enabled(), {"alpha.jar"})

    def test_apply_refuses_while_game_running(self):
        self.main.game_running = True
        self.main._running_version = "1.21.4"
        self.config.version_mod_presets = {
            "1.21.4": [{"name": "生存", "mods": ["beta.jar"]}]
        }
        before = self._enabled()
        self.page._apply_preset("生存")
        self.assertEqual(self._enabled(), before)
        self.assertIn("游戏正在运行", self.main.toasts[-1][0])

    def test_apply_unknown_preset_is_safe(self):
        self.page._apply_preset("不存在")
        self.assertEqual(self._enabled(), {"alpha.jar", "gamma.jar"})
        self.assertIn("不存在", self.main.toasts[-1][0])


class PresetDialogTests(unittest.TestCase):
    def test_dialog_lists_presets(self):
        class _Page:
            _active_preset = "生存"

            def _presets(self):
                return [
                    {"name": "生存", "mods": ["alpha.jar"]},
                    {"name": "纯净", "mods": []},
                ]

        dialog = mods_page.ModPresetDialog(None, _Page())
        try:
            self.assertTrue(dialog.scroll.isVisibleTo(dialog))
            self.assertEqual(dialog.rows_layout.count(), 3)  # 2 行 + 末尾 stretch
        finally:
            dialog.close()


if __name__ == "__main__":
    unittest.main()
