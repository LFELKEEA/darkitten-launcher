"""无边框弹窗的尺寸 / 拖动 / 迁移后台行为测试（离屏运行）。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from darkitten.ui.dialogs import ConfirmDialog  # noqa: E402


class _FakeMain(QWidget):
    java_installs_changed = Signal()

    def __init__(self, game_dir: Path) -> None:
        super().__init__()
        self.calls: list[tuple] = []
        self.java_installs = []
        self.versions = []
        self.selected_version = ""
        self._tray = None
        self.config = SimpleNamespace(
            game_path=game_dir,
            java_path="",
            version_isolation=True,
            download_source="auto",
            download_threads=4,
            last_version="",
            save=lambda: None,
            loader_for=lambda _version: "",
        )

    def ensure_java_detected(self) -> None:
        self.calls.append(("ensure_java",))

    def game_version_summaries(self):
        return []

    def version_label(self, summary) -> str:
        return summary.id

    def loader_profile_for(self, _version_id):
        return None

    def toast(self, text: str, kind: str = "info") -> None:
        self.calls.append(("toast", text, kind))

    def set_status(self, text: str, kind: str = "idle") -> None:
        self.calls.append(("status", text, kind))

    def refresh_versions(self) -> None:
        self.calls.append(("refresh",))

    def select_version(self, version_id: str) -> None:
        self.calls.append(("select", version_id))


class DialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def test_dialog_height_is_limited_to_screen(self) -> None:
        dialog = ConfirmDialog(None, "测试", "内容")
        screen = dialog.screen() or QApplication.primaryScreen()
        self.assertIsNotNone(screen)
        self.assertLessEqual(
            dialog.maximumHeight(),
            max(360, screen.availableGeometry().height() - 96),
        )
        dialog.deleteLater()

    def test_migration_close_goes_background_while_busy(self) -> None:
        from darkitten.ui.migration_dialog import MigrationDialog

        with tempfile.TemporaryDirectory() as tmp:
            main = _FakeMain(Path(tmp))
            dialog = MigrationDialog(main, "")
            dialog._busy = True
            dialog._set_busy(True)
            self.assertTrue(dialog.background_btn.isVisibleTo(dialog))
            dialog.reject()
            self.assertTrue(dialog._background)
            self.assertFalse(dialog.isVisible())
            self.assertTrue(
                any(call[0] == "status" and call[2] == "busy" for call in main.calls)
            )
            dialog.reveal()
            self.assertTrue(dialog.isVisible())
            self.assertFalse(dialog._background)
            dialog._busy = False
            dialog.deleteLater()


if __name__ == "__main__":
    unittest.main()
