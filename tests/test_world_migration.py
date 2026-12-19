"""存档迁移到服务器：目标选择对话框。"""

from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from darkitten.ui.world_manager_dialog import ServerTargetDialog  # noqa: E402


class ServerTargetDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def _dialog(self, running: set[str] | None = None) -> ServerTargetDialog:
        source = SimpleNamespace(name="我的世界", version_text="1.21.4")
        servers = [
            SimpleNamespace(
                folder="srv-a",
                name="朋友服",
                kind="paper",
                mc_version="1.21.4",
            ),
            SimpleNamespace(
                folder="srv-b",
                name="模组服",
                kind="fabric",
                mc_version="1.20.1",
            ),
        ]
        dialog = ServerTargetDialog(None, source, servers, running or set())
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_defaults_to_new_server_and_lists_installed(self) -> None:
        dialog = self._dialog()
        self.assertEqual(dialog.combo.count(), 3)
        self.assertEqual(dialog.selected_folder(), "")
        self.assertIn("新建服务端", dialog.combo.itemText(0))
        self.assertIn("朋友服", dialog.combo.itemText(1))
        self.assertIn("Fabric", dialog.combo.itemText(2))

    def test_running_server_is_marked(self) -> None:
        dialog = self._dialog({"srv-b"})
        self.assertIn("运行中", dialog.combo.itemText(2))
        self.assertNotIn("运行中", dialog.combo.itemText(1))

    def test_selected_folder_returns_server_path(self) -> None:
        dialog = self._dialog()
        dialog.combo.setCurrentIndex(1)
        self.assertEqual(dialog.selected_folder(), "srv-a")
        dialog.combo.setCurrentIndex(0)
        self.assertEqual(dialog.selected_folder(), "")


if __name__ == "__main__":
    unittest.main()
