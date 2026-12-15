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

from PySide6.QtCore import QEvent, QPoint, Qt, Signal  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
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

    def test_plain_dialog_keeps_natural_height(self) -> None:
        """普通弹窗不再套外层滚动区，高度按内容撑开，不能缩成一条。"""
        dialog = ConfirmDialog(None, "测试", "内容")
        self.assertIsNone(dialog._body_scroll)
        self.assertIsNone(dialog.body_host)
        self.assertGreaterEqual(dialog.height(), 100)
        dialog.deleteLater()

    def test_scrollable_dialog_fits_content_and_screen(self) -> None:
        """迁移这类长窗口：内容放得下时完整展示，放不下才滚动。"""
        from darkitten.ui.migration_dialog import MigrationDialog

        with tempfile.TemporaryDirectory() as tmp:
            main = _FakeMain(Path(tmp))
            dialog = MigrationDialog(main, "")
            dialog.show()
            screen = dialog.screen() or QApplication.primaryScreen()
            self.assertIsNotNone(screen)
            self.assertIsNotNone(dialog._body_scroll)
            self.assertLessEqual(
                dialog.height(), screen.availableGeometry().height()
            )
            self.assertLessEqual(
                dialog.maximumHeight(),
                max(360, screen.availableGeometry().height() - 96),
            )
            self.assertGreater(dialog._body_scroll.height(), 200)
            # 标题栏只占内容高度，窗口有富余空间时不能被拉伸，
            # 否则标题下方会出现一大块空白。
            self.assertEqual(
                dialog._title_bar.height(),
                dialog._title_bar.sizeHint().height(),
            )
            # 窗口高度应当正好等于固定区域加滚动区，没有多余空间。
            self.assertLessEqual(
                abs(
                    dialog.height()
                    - (dialog._chrome_height() + dialog._body_scroll.height())
                ),
                2,
            )
            hint = dialog.body_host.sizeHint().height()
            limit = dialog.maximumHeight() - (
                dialog.height() - dialog._body_scroll.height()
            )
            self.assertGreaterEqual(
                dialog._body_scroll.height(), min(hint, max(80, limit)) - 2
            )
            dialog._busy = False
            dialog.deleteLater()

    def test_dialog_drags_from_title_bar_only(self) -> None:
        """标题栏可以拖动窗口，正文区域拖动不能把窗口带跑。"""
        app = QApplication.instance()
        dialog = ConfirmDialog(None, "测试", "内容")
        dialog.show()
        dialog.move(80, 80)
        start = dialog.pos()

        def send_drag(target) -> None:
            press = QMouseEvent(
                QEvent.Type.MouseButtonPress,
                QPoint(20, 8),
                target.mapToGlobal(QPoint(20, 8)),
                Qt.LeftButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
            app.sendEvent(target, press)
            move = QMouseEvent(
                QEvent.Type.MouseMove,
                QPoint(40, 28),
                target.mapToGlobal(QPoint(40, 28)),
                Qt.NoButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
            app.sendEvent(target, move)

        send_drag(dialog)
        self.assertEqual(dialog.pos(), start)

        send_drag(dialog._title_bar)
        self.assertNotEqual(dialog.pos(), start)
        dialog.deleteLater()

    def test_command_palette_constructs_before_input_exists(self) -> None:
        # 基类构造期间标题栏就会分发事件；此时 input 还没创建，不能崩。
        from darkitten.ui.command_palette import CommandPalette

        dialog = CommandPalette(
            None,
            [
                {
                    "id": "download",
                    "title": "下载",
                    "subtitle": "打开下载页",
                    "keywords": "download",
                }
            ],
        )
        self.assertIsNotNone(dialog.input)
        self.assertEqual(dialog.list.count(), 1)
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
