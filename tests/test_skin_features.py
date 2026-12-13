"""正版玩家皮肤查询与皮肤库导出下载的回归测试。"""

from __future__ import annotations

import base64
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

from PySide6.QtCore import QObject, Qt, Signal  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from darkitten.accounts import (  # noqa: E402
    Account,
    create_offline_account,
    load_accounts,
    primary_account,
)
from darkitten.skin_library import (  # noqa: E402
    LibrarySkin,
    SkinLibraryError,
    add_skin,
    ensure_library,
    export_skin,
    list_skins,
    path_matches,
)
from darkitten.skins import (  # noqa: E402
    SkinError,
    SkinFile,
    _session_texture,
    fetch_player_skin,
    normalize_player_name,
)
from darkitten.ui.account_picker import AccountPickerDialog  # noqa: E402
from darkitten.ui.pages.skin import LibrarySkinCard, SkinPage  # noqa: E402


def make_png(path: Path, width: int = 64, height: int = 64) -> bytes:
    image = QImage(width, height, QImage.Format_ARGB32)
    image.fill(0)
    if not image.save(str(path), "PNG"):
        raise RuntimeError("无法生成测试 PNG")
    return path.read_bytes()


def texture_value(
    model: str = "",
    url: str = "https://textures.minecraft.net/texture/abc",
) -> str:
    skin: dict = {"url": url}
    if model:
        skin["metadata"] = {"model": model}
    payload = {"textures": {"SKIN": skin}}
    return base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")


class PlayerNameTests(unittest.TestCase):
    def test_accepts_valid_names(self):
        self.assertEqual(normalize_player_name("  Notch "), "Notch")
        self.assertEqual(normalize_player_name("a_b_123"), "a_b_123")

    def test_rejects_bad_names(self):
        for value in ("", "ab", "a" * 17, "玩家", "bad-name", "bad name"):
            with self.subTest(value=value):
                with self.assertRaises(SkinError):
                    normalize_player_name(value)


class SessionTextureTests(unittest.TestCase):
    def test_reads_slim_model(self):
        profile = {
            "properties": [{"name": "textures", "value": texture_value("slim")}]
        }
        url, variant = _session_texture(profile)
        self.assertTrue(url.endswith("/abc"))
        self.assertEqual(variant, "slim")

    def test_skips_broken_value_and_reads_classic(self):
        profile = {
            "properties": [
                {"name": "textures", "value": "!!!not-base64!!!"},
                {"name": "textures", "value": texture_value("")},
            ]
        }
        _, variant = _session_texture(profile)
        self.assertEqual(variant, "classic")

    def test_default_skin_has_no_url(self):
        self.assertEqual(_session_texture({"properties": []}), ("", "classic"))


class FetchPlayerSkinTests(unittest.TestCase):
    def test_fetch_downloads_and_marks_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = make_png(Path(tmp) / "skin.png", 64, 32)
            profile = {
                "properties": [
                    {"name": "textures", "value": texture_value("slim")}
                ]
            }
            with mock.patch(
                "darkitten.skins._read_json",
                side_effect=[
                    {"id": "abc123", "name": "Notch"},
                    profile,
                ],
            ), mock.patch(
                "darkitten.skins._download_skin_bytes", return_value=data
            ):
                player = fetch_player_skin("Notch")
        self.assertEqual(player.name, "Notch")
        self.assertEqual(player.uuid, "abc123")
        self.assertEqual(player.variant, "classic")  # 64×32 不支持 Slim
        self.assertTrue(player.file.legacy)
        self.assertEqual(player.url, "https://textures.minecraft.net/texture/abc")

    def test_default_skin_raises(self):
        with mock.patch(
            "darkitten.skins._read_json",
            side_effect=[{"id": "abc", "name": "Notch"}, {"properties": []}],
        ), self.assertRaises(SkinError):
            fetch_player_skin("Notch")

    def test_unknown_player_raises(self):
        with mock.patch("darkitten.skins._read_json", return_value=None):
            with self.assertRaises(SkinError):
                fetch_player_skin("Nobody")


class ExportSkinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.library = self.root / "library"
        patcher = mock.patch.multiple(
            "darkitten.skin_library",
            LIBRARY_DIR=self.library,
            INDEX_PATH=self.library / "index.json",
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def _add(self):
        data = make_png(self.root / "source.png")
        skin = SkinFile(image=QImage(), data=data)
        return add_skin(skin, name="测试皮肤", variant="slim", source="unit")

    def test_export_copies_png(self):
        entry = self._add()
        out_dir = self.root / "out"
        out_dir.mkdir()
        result = export_skin(entry.id, out_dir / "我的皮肤")
        self.assertEqual(result, out_dir / "我的皮肤.png")
        self.assertEqual(result.read_bytes(), entry.path.read_bytes())

    def test_export_missing_entry(self):
        with self.assertRaises(SkinLibraryError):
            export_skin("deadbeefdeadbeef", self.root / "x.png")

    def test_export_missing_folder(self):
        entry = self._add()
        with self.assertRaises(SkinLibraryError):
            export_skin(entry.id, self.root / "nope" / "x.png")


class LibraryNameRepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.library = self.root / "library"
        patcher = mock.patch.multiple(
            "darkitten.skin_library",
            LIBRARY_DIR=self.library,
            INDEX_PATH=self.library / "index.json",
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def _add(self, name="恶魔小猫 细", source="D:/LFELKEEA/恶魔小猫 细.png"):
        data = make_png(self.root / "source.png")
        skin = SkinFile(image=QImage(), data=data)
        return add_skin(skin, name=name, variant="slim", source=source)

    def test_ensure_library_skips_active_library_file(self):
        entry = self._add()
        cfg = SimpleNamespace(
            skin_path=str(entry.path),
            skin_variant="slim",
            save=lambda: None,
        )
        entries = ensure_library(cfg)
        self.assertEqual([item.name for item in entries], ["恶魔小猫 细"])
        self.assertEqual(cfg.skin_path, str(entry.path))

    def test_read_entries_restores_name_from_source(self):
        entry = self._add()
        index_path = self.library / "index.json"
        payload = json.loads(index_path.read_text(encoding="utf-8"))
        payload["entries"][0]["name"] = entry.id
        index_path.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        self.assertEqual([item.name for item in list_skins()], ["恶魔小猫 细"])

    def test_hash_name_cannot_overwrite_meaningful_name(self):
        entry = self._add()
        again = add_skin(
            SkinFile(image=QImage(), data=entry.path.read_bytes()),
            name=entry.id,
        )
        self.assertEqual(again.name, "恶魔小猫 细")

    def test_external_skin_is_still_imported(self):
        external = self.root / "外部皮肤.png"
        make_png(external)
        cfg = SimpleNamespace(
            skin_path=str(external),
            skin_variant="classic",
            save=lambda: None,
        )
        entries = ensure_library(cfg)
        self.assertEqual([item.name for item in entries], ["外部皮肤"])
        self.assertTrue(path_matches(entries[0], cfg.skin_path))


class LibraryCardSignalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_download_button_emits_entry_id(self):
        entry = LibrarySkin(
            id="abc12345", name="测试", filename="x.png", hash="hash"
        )
        card = LibrarySkinCard(entry, QImage(), False)
        seen: list[str] = []
        card.download_requested.connect(seen.append)
        button = next(
            item
            for item in card.findChildren(QPushButton)
            if "下载" in item.toolTip()
        )
        button.click()
        self.assertEqual(seen, ["abc12345"])
        card.deleteLater()

    def test_click_card_requests_preview(self):
        entry = LibrarySkin(
            id="abc12345", name="测试", filename="x.png", hash="hash"
        )
        card = LibrarySkinCard(entry, QImage(), False)
        seen: list[str] = []
        card.preview_requested.connect(seen.append)
        QTest.mouseClick(card, Qt.LeftButton, pos=card.rect().center())
        self.assertEqual(seen, ["abc12345"])
        card.deleteLater()

    def test_use_button_does_not_request_preview(self):
        entry = LibrarySkin(
            id="abc12345", name="测试", filename="x.png", hash="hash"
        )
        card = LibrarySkinCard(entry, QImage(), False)
        seen: list[str] = []
        card.preview_requested.connect(seen.append)
        button = next(
            item
            for item in card.findChildren(QPushButton)
            if item.text() == "使用"
        )
        button.click()
        self.assertEqual(seen, [])
        card.deleteLater()


class LibraryPreviewTests(unittest.TestCase):
    """单击预览只影响左侧 3D 预览，不能修改账户正在使用的皮肤。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.library = self.root / "library"
        patcher = mock.patch.multiple(
            "darkitten.skin_library",
            LIBRARY_DIR=self.library,
            INDEX_PATH=self.library / "index.json",
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.entry = add_skin(
            SkinFile(image=QImage(), data=make_png(self.root / "preview.png")),
            name="预览皮肤",
            variant="slim",
            source="D:/skins/预览皮肤.png",
        )

    def _blank_page(self):
        page = SkinPage.__new__(SkinPage)
        page._previewing_id = ""
        page._skin_file = None
        page._target = Account.offline("Tester")
        page.preview = mock.Mock()
        page.size_badge = mock.Mock()
        page.model_badge = mock.Mock()
        page._refresh_library = mock.Mock()
        page._set_status = mock.Mock()
        return page

    def test_preview_does_not_apply_skin_to_account(self):
        page = self._blank_page()
        page._preview_library_skin(self.entry.id)
        self.assertEqual(page._target.skin_path, "")
        self.assertEqual(page._previewing_id, self.entry.id)
        page.preview.set_skin.assert_called_once()
        page.preview.set_variant.assert_called_once_with("slim")

    def test_player_lookup_only_previews_and_adds_to_library(self):
        page = SkinPage.__new__(SkinPage)
        page._player_worker = mock.Mock()
        page._busy = True
        page._update_buttons = mock.Mock()
        page._set_status = mock.Mock()
        page._preview_library_skin = mock.Mock()
        page._activate_entry = mock.Mock()
        page.main = mock.Mock()
        player = SimpleNamespace(
            name="Notch",
            variant="classic",
            url="https://textures.minecraft.net/texture/abc",
            file=SkinFile(
                image=QImage(),
                data=make_png(self.root / "notch.png"),
            ),
        )
        page._on_player_skin_loaded(player, "")
        page._preview_library_skin.assert_called_once()
        page._activate_entry.assert_not_called()
        names = [item.name for item in list_skins()]
        self.assertIn("Notch", names)
        page.main.toast.assert_called_once()
        self.assertIn("使用", page.main.toast.call_args[0][0])


class _FakeMain(QObject):
    account_changed = Signal()

    def __init__(self, config):
        super().__init__()
        self.config = config
        self.opened_skin_account = None
        self.page = ""
        self.toasts: list[tuple[str, str]] = []

    def current_account(self):
        return primary_account(self.config)

    def display_name(self):
        return self.current_account().display_name

    def toast(self, text, kind="info"):
        self.toasts.append((text, kind))

    def switch_page(self, name):
        self.page = name

    def open_skin_for_account(self, account):
        self.opened_skin_account = account
        self.page = "skin"


class SkinPageSmokeTests(unittest.TestCase):
    """真实的皮肤页冒烟：预览不应用，点“使用”才写入账户。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.library = self.root / "library"
        patcher = mock.patch.multiple(
            "darkitten.skin_library",
            LIBRARY_DIR=self.library,
            INDEX_PATH=self.library / "index.json",
            local_skin_path=mock.Mock(return_value=self.root / "local-skin.png"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        sync = mock.patch(
            "darkitten.ui.pages.skin.sync_preview_copy",
            return_value=self.root / "local-skin.png",
        )
        sync.start()
        self.addCleanup(sync.stop)
        self.config = SimpleNamespace(
            accounts=[Account.offline("Steve").to_entry()],
            primary_account="offline:steve",
            player_name="Steve",
            account={},
            skin_path="",
            skin_variant="classic",
            save=mock.Mock(),
        )
        self.main = _FakeMain(self.config)
        self.page = SkinPage(self.main)
        self.addCleanup(self.page.deleteLater)

    def test_preview_card_does_not_apply(self):
        entry = add_skin(
            SkinFile(
                image=QImage(),
                data=make_png(self.root / "a.png"),
            ),
            name="库内皮肤",
            variant="slim",
            source="D:/skins/库内皮肤.png",
        )
        self.page._preview_library_skin(entry.id)
        self.assertEqual(self.page._target.skin_path, "")
        self.assertEqual(self.page._previewing_id, entry.id)
        self.page._use_library_skin(entry.id)
        self.assertEqual(Path(self.page._target.skin_path), entry.path)
        self.assertEqual(self.page._previewing_id, "")

    def test_account_card_has_offline_create_button(self):
        self.assertEqual(self.page.new_account_btn.toolTip(), "创建离线账号")


class _HomeFakeMain(QObject):
    versions_changed = Signal()
    install_finished = Signal()
    selection_changed = Signal(str)
    account_changed = Signal()

    def __init__(self, config):
        super().__init__()
        self.config = config
        self.selected_version = ""
        self.versions = []
        self.launch_active = False
        self.game_running = False
        self.install_active = False
        self.opened_skin_account = None
        self.page = ""

    def game_version_summaries(self):
        return []

    def current_account(self):
        return primary_account(self.config)

    def display_name(self):
        return self.current_account().display_name

    def toast(self, *args, **kwargs):
        pass

    def switch_page(self, name):
        self.page = name

    def open_skin_for_account(self, account):
        self.opened_skin_account = account
        self.page = "skin"

    def __getattr__(self, name):
        if name.startswith(("open_", "refresh_", "complete_")):
            return lambda *args, **kwargs: None
        raise AttributeError(name)


class HomeAccountCardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_account_card_links_to_skin_page(self):
        from darkitten.ui.pages.home import HomePage

        config = SimpleNamespace(
            accounts=[Account.offline("Steve").to_entry()],
            primary_account="offline:steve",
            player_name="Steve",
            account={},
            skin_path="",
            skin_variant="classic",
            last_version="",
            version_name=lambda _vid: "",
            save=mock.Mock(),
        )
        main = _HomeFakeMain(config)
        page = HomePage(main)
        self.addCleanup(page.deleteLater)
        labels = [item.text() for item in page.findChildren(QPushButton)]
        self.assertIn("管理皮肤", labels)
        self.assertIn("创建离线账号", labels)
        skin_button = next(
            item for item in page.findChildren(QPushButton)
            if item.text() == "管理皮肤"
        )
        skin_button.click()
        self.assertEqual(main.page, "skin")
        self.assertEqual(main.opened_skin_account.name, "Steve")


class CreateOfflineAccountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _config(self):
        return SimpleNamespace(
            accounts=[Account.offline("Steve").to_entry()],
            save=mock.Mock(),
            primary_account="offline:steve",
            account={},
            player_name="Steve",
            skin_path="",
            skin_variant="classic",
        )

    def test_create_offline_account_saves_and_rejects_duplicates(self):
        cfg = self._config()
        account = create_offline_account(cfg, "Alex")
        self.assertEqual(account.name, "Alex")
        self.assertEqual([item.name for item in load_accounts(cfg)], ["Steve", "Alex"])
        cfg.save.assert_called_once()
        with self.assertRaises(ValueError):
            create_offline_account(cfg, "Alex")
        with self.assertRaises(ValueError):
            create_offline_account(cfg, "bad name")

    def test_picker_can_add_offline_account(self):
        cfg = self._config()
        dialog = AccountPickerDialog(
            None,
            [Account.offline("Steve")],
            Account.offline("Steve"),
            config=cfg,
        )
        created: list = []
        dialog.account_created.connect(created.append)
        account = dialog._add_offline_account("Alex")
        self.assertIsNotNone(account)
        self.assertEqual(created[0].name, "Alex")
        self.assertEqual([item.name for item in load_accounts(cfg)], ["Steve", "Alex"])
        self.assertIsNone(dialog._add_offline_account("Alex"))
        labels = [item.text() for item in dialog.findChildren(QPushButton)]
        self.assertIn("创建离线账号", labels)
        dialog.deleteLater()


if __name__ == "__main__":
    unittest.main()
