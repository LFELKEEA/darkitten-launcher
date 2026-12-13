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

from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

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
from darkitten.ui.pages.skin import LibrarySkinCard  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
