"""服务端插件/Mod 的复制粘贴与按服务端保存的启用方案。"""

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

from darkitten import config as config_mod  # noqa: E402
from darkitten.config import Config  # noqa: E402
from darkitten.mods import mod_base_name  # noqa: E402
from darkitten.servers import ServerInfo, list_addons  # noqa: E402
from darkitten.ui.pages import server as server_page  # noqa: E402


class ServerPresetConfigTests(unittest.TestCase):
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

    def test_normalizes_server_preset_entries(self) -> None:
        cfg = self._load_with(
            {
                "server_addon_presets": {
                    "srv-a": [
                        {
                            "name": "  生电  ",
                            "mods": ["a.jar", " a.jar ", "", "b.jar"],
                        },
                        {"name": "", "mods": ["x.jar"]},
                        {"name": "坏数据", "mods": "a.jar"},
                        "not-a-dict",
                    ],
                    "   ": [{"name": "无目录", "mods": []}],
                }
            }
        )
        self.assertEqual(
            cfg.server_addon_presets,
            {"srv-a": [{"name": "生电", "mods": ["a.jar", "b.jar"]}]},
        )

    def test_wrong_top_level_type_becomes_empty(self) -> None:
        cfg = self._load_with({"server_addon_presets": ["nope"]})
        self.assertEqual(cfg.server_addon_presets, {})

    def test_save_and_load_round_trip(self) -> None:
        with mock.patch.object(config_mod, "CONFIG_PATH", self.path):
            cfg = Config()
            cfg.server_addon_presets = {
                "srv-a": [{"name": "生存", "mods": ["a.jar"]}]
            }
            cfg.save()
            loaded = Config.load()
        self.assertEqual(loaded.server_addon_presets, cfg.server_addon_presets)


class _FakeConfig:
    def __init__(self) -> None:
        self.server_addon_presets: dict[str, list[dict]] = {}
        self.save_count = 0

    def save(self) -> None:
        self.save_count += 1


class _FakeMain:
    def __init__(self) -> None:
        self.config = _FakeConfig()
        self.toasts: list[tuple[str, str]] = []

    def toast(self, text: str, kind: str = "info") -> None:
        self.toasts.append((text, kind))


class _ServerPageTestsBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.info = self._server("srv")
        for name in ("alpha.jar", "beta.jar.disabled", "gamma.jar"):
            (self.root / "srv" / "mods" / name).write_bytes(
                b"PK\x03\x04dummy"
            )
        self.patcher = mock.patch(
            "darkitten.servers.SERVERS_DIR", self.root
        )
        self.patcher.start()
        self.main = _FakeMain()
        self.page = self._page(self.info)

    def tearDown(self) -> None:
        self.patcher.stop()
        self.tmp.cleanup()

    def _server(self, folder: str) -> ServerInfo:
        (self.root / folder / "mods").mkdir(parents=True)
        return ServerInfo(
            folder=folder,
            name=folder,
            kind="fabric",
            mc_version="1.21.1",
        )

    def _page(self, info: ServerInfo):
        page = server_page.ServerPage.__new__(server_page.ServerPage)
        page.main = self.main
        page.servers = [info]
        page._selected_folder = info.folder
        page._processes = {}
        page._addon_files = list_addons(info)
        page._addon_selected = set()
        page._addon_rows = []
        page._addon_clipboard = []
        page._addon_view_folder = info.folder
        page._addon_preset_syncing = False
        page._active_preset = ""
        page.refresh_addons = lambda: setattr(
            page, "_addon_files", list_addons(info)
        )
        page._reload_presets = lambda select=None: None
        page._sync_addon_toolbar = lambda: None
        return page

    def _select_page(self, info: ServerInfo):
        self.page.servers = [info]
        self.page._selected_folder = info.folder
        self.page._addon_files = list_addons(info)
        self.page.refresh_addons = lambda: setattr(
            self.page, "_addon_files", list_addons(info)
        )

    def _enabled(self, info: ServerInfo | None = None) -> set[str]:
        info = info or self.info
        return {
            mod_base_name(addon.filename)
            for addon in list_addons(info)
            if addon.enabled
        }


class ServerPresetPageTests(_ServerPageTestsBase):
    def test_presets_scoped_by_server_folder(self) -> None:
        self.main.config.server_addon_presets = {
            "srv": [{"name": "生电", "mods": ["alpha.jar"]}],
            "other": [{"name": "其它", "mods": []}],
        }
        self.assertEqual(
            [item["name"] for item in self.page._presets()], ["生电"]
        )

    def test_store_presets_writes_and_removes(self) -> None:
        self.page._store_presets([{"name": "生电", "mods": []}], select="生电")
        self.assertEqual(
            self.main.config.server_addon_presets["srv"],
            [{"name": "生电", "mods": []}],
        )
        self.page._store_presets([])
        self.assertNotIn("srv", self.main.config.server_addon_presets)
        self.assertEqual(self.main.config.save_count, 2)

    def test_apply_enables_saved_and_disables_others(self) -> None:
        self.main.config.server_addon_presets = {
            "srv": [{"name": "生电", "mods": ["alpha.jar", "beta.jar"]}]
        }
        self.page._apply_preset("生电")
        self.assertEqual(self._enabled(), {"alpha.jar", "beta.jar"})
        self.assertEqual(self.page._active_preset, "生电")
        self.assertEqual(self.main.toasts[-1][1], "success")

    def test_apply_reports_missing_addons(self) -> None:
        self.main.config.server_addon_presets = {
            "srv": [{"name": "缺件", "mods": ["alpha.jar", "ghost.jar"]}]
        }
        self.page._apply_preset("缺件")
        message = self.main.toasts[-1][0]
        self.assertIn("不在当前服务端", message)
        self.assertEqual(self._enabled(), {"alpha.jar"})

    def test_apply_refuses_while_server_running(self) -> None:
        self.main.config.server_addon_presets = {
            "srv": [{"name": "生电", "mods": ["beta.jar"]}]
        }
        self.page._processes["srv"] = mock.Mock()
        before = self._enabled()
        self.page._apply_preset("生电")
        self.assertEqual(self._enabled(), before)
        self.assertIn("服务端正在运行", self.main.toasts[-1][0])

    def test_apply_unknown_preset_is_safe(self) -> None:
        self.page._apply_preset("不存在")
        self.assertEqual(self._enabled(), {"alpha.jar", "gamma.jar"})


class ServerAddonClipboardTests(_ServerPageTestsBase):
    def test_copy_selected_fills_clipboard(self) -> None:
        self.page._addon_selected = {"alpha.jar"}
        self.page._copy_selected_addons()
        self.assertEqual(len(self.page._addon_clipboard), 1)
        self.assertEqual(
            self.page._addon_clipboard[0].name, "alpha.jar"
        )
        self.assertIn("已复制", self.main.toasts[-1][0])

    def test_paste_copies_addons_to_other_server(self) -> None:
        other = self._server("srv-b")
        self._select_page(other)
        self.page._addon_clipboard = [
            self.root / "srv" / "mods" / "alpha.jar"
        ]
        self.page._paste_addons()
        target = self.root / "srv-b" / "mods" / "alpha.jar"
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), b"PK\x03\x04dummy")
        self.assertIn("已粘贴", self.main.toasts[-1][0])

    def test_paste_keeps_disabled_state(self) -> None:
        other = self._server("srv-b")
        self._select_page(other)
        self.page._addon_clipboard = [
            self.root / "srv" / "mods" / "beta.jar.disabled"
        ]
        self.page._paste_addons()
        self.assertTrue(
            (self.root / "srv-b" / "mods" / "beta.jar.disabled").is_file()
        )

    def test_paste_does_not_overwrite(self) -> None:
        other = self._server("srv-b")
        (self.root / "srv-b" / "mods" / "alpha.jar").write_bytes(b"old")
        self._select_page(other)
        self.page._addon_clipboard = [
            self.root / "srv" / "mods" / "alpha.jar"
        ]
        self.page._paste_addons()
        self.assertEqual(
            (self.root / "srv-b" / "mods" / "alpha.jar").read_bytes(), b"old"
        )
        self.assertIn("未覆盖", self.main.toasts[-1][0])

    def test_paste_skips_same_directory(self) -> None:
        self.page._addon_clipboard = [
            self.root / "srv" / "mods" / "alpha.jar"
        ]
        self.page._paste_addons()
        self.assertIn("已在当前服务端", self.main.toasts[-1][0])

    def test_paste_refuses_while_server_running(self) -> None:
        other = self._server("srv-b")
        self._select_page(other)
        self.page._processes["srv-b"] = mock.Mock()
        self.page._addon_clipboard = [
            self.root / "srv" / "mods" / "alpha.jar"
        ]
        self.page._paste_addons()
        self.assertFalse(
            (self.root / "srv-b" / "mods" / "alpha.jar").exists()
        )
        self.assertIn("请先停止", self.main.toasts[-1][0])

    def test_batch_toggle_changes_selected_only(self) -> None:
        self.page._addon_selected = {"alpha.jar", "gamma.jar"}
        self.page._batch_toggle_addons(False)
        self.assertEqual(self._enabled(), set())
        self.assertEqual(self.page._addon_selected, set())


if __name__ == "__main__":
    unittest.main()
