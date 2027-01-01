"""材质包页面的离屏构造与启停测试。"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QObject, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from darkitten.ui.pages.packs import PackRow, PacksPage  # noqa: E402

META = {"pack": {"pack_format": 34, "description": "测试材质"}}
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class _FakeConfig:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.version_isolation = True

    def resourcepacks_path(self, version_id: str) -> Path:
        return self.root / ("versions/" + version_id if version_id else "") / "resourcepacks"


class _FakeMain(QObject):
    versions_changed = Signal()
    selection_changed = Signal(str)

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.config = _FakeConfig(root)
        self.selected_version = "1.21.1"
        self._theme_revision = 0
        self.game_running = False
        self._running_version = ""
        self.toasts: list[tuple[str, str]] = []
        self.statuses: list[tuple[str, str]] = []

    def version_display(self, version_id: str) -> str:
        return version_id

    def toast(self, text: str, kind: str = "info") -> None:
        self.toasts.append((text, kind))

    def set_status(self, text: str, kind: str = "idle") -> None:
        self.statuses.append((text, kind))


def _make_zip(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("pack.mcmeta", json.dumps(META))
        zf.writestr("pack.png", PNG_1X1)


class PacksPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_build_list_and_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main = _FakeMain(root)
            packs_dir = main.config.resourcepacks_path("1.21.1")
            _make_zip(packs_dir / "sakura.zip")
            _make_zip(packs_dir / "winter.zip")

            page = PacksPage(main, None)
            page.on_show()
            self.assertEqual(page.count_label.text(), "2 / 2")
            self.assertTrue(page.scroll.isVisibleTo(page))

            pack = page._packs[0]
            page._toggle_pack(pack, False)
            self.assertFalse(pack.path.exists())
            self.assertTrue(
                (packs_dir / (pack.filename + ".disabled")).is_file()
            )
            self.assertEqual(page.count_label.text(), "2 / 2")
            self.assertEqual(len(page._packs), 2)
            # 启用的排在前面，禁用的排在后面
            self.assertTrue(page._packs[0].enabled)
            self.assertFalse(page._packs[1].enabled)

            page._filter = "disabled"
            page.refresh_packs(force=True)
            self.assertEqual(page.count_label.text(), "1 / 2")
            page.deleteLater()

    def test_selection_change_switches_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main = _FakeMain(root)
            _make_zip(
                main.config.resourcepacks_path("1.21.1") / "one.zip"
            )
            _make_zip(
                main.config.resourcepacks_path("1.20.1") / "two.zip"
            )
            page = PacksPage(main, None)
            page.on_show()
            self.assertEqual(len(page._packs), 1)
            main.selected_version = "1.20.1"
            main.selection_changed.emit("1.20.1")
            self.assertEqual(len(page._packs), 1)
            self.assertEqual(page._packs[0].name, "two")
            page.deleteLater()

    @staticmethod
    def _rows(page: PacksPage) -> int:
        layout = page.list_layout
        return sum(
            1
            for index in range(layout.count())
            if isinstance(layout.itemAt(index).widget(), PackRow)
        )

    def test_stale_batch_stops_after_refresh(self) -> None:
        """刷新后旧的 singleShot 批次不能再往新列表里插旧条目。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main = _FakeMain(root)
            packs_dir = main.config.resourcepacks_path("1.21.1")
            for index in range(3):
                _make_zip(packs_dir / f"batch{index}.zip")
            page = PacksPage(main, None)
            page.on_show()

            ticks = iter(range(200))
            with mock.patch(
                "darkitten.ui.pages.packs.time.perf_counter",
                side_effect=lambda: float(next(ticks)),
            ):
                page.refresh_packs(force=True)
                self.assertEqual(self._rows(page), 1)
                page.refresh_packs(force=True)
                self.assertEqual(self._rows(page), 1)
                for _ in range(8):
                    QApplication.processEvents()
            # 旧批次发现代次变了会停手，只剩新批次的 3 行。
            self.assertEqual(self._rows(page), 3)
            page.deleteLater()

    def test_empty_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main = _FakeMain(Path(tmp))
            page = PacksPage(main, None)
            page.on_show()
            self.assertTrue(page.empty.isVisibleTo(page))
            self.assertFalse(page.scroll.isVisibleTo(page))
            self.assertIn("还没有材质包", page.empty_title.text())
            page.deleteLater()


if __name__ == "__main__":
    unittest.main()
