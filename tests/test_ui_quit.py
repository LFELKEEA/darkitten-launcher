from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication

from darkitten.ui import main_window as main_window_module


class _FakeConfig:
    background_enabled = True

    def __init__(self) -> None:
        self.saved = 0

    def save(self) -> None:
        self.saved += 1


class _FakeDownloadCenter:
    def has_running(self) -> bool:
        return False


class _FakeServerPage:
    def running_server_names(self) -> list[str]:
        return []

    def shutdown(self) -> None:
        pass


class _FakeRoomPage:
    def shutdown(self) -> None:
        pass


class _FakeWindow:
    """只承载 closeEvent，避免为了测试退出分支去创建整个主窗口。"""

    from darkitten.ui.main_window import MainWindow

    closeEvent = MainWindow.closeEvent

    def __init__(self) -> None:
        self._force_quit = False
        self._close_choice_dialog = None
        self._tray = object()
        self.config = _FakeConfig()
        self.download_center = _FakeDownloadCenter()
        self.install_active = False
        self.install_worker = None
        self._migration_dialog = None
        self.server_page = _FakeServerPage()
        self.room_page = _FakeRoomPage()
        self.game_sessions = {}
        self.choice_shown = 0
        self._teardown_tray = lambda: None

    def background_active(self) -> bool:
        return True

    def _show_close_choice(self) -> None:
        self.choice_shown += 1

    def _quit_application(self) -> None:
        self.quit_called = True

    def isMaximized(self) -> bool:
        return True


class ProgrammaticQuitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def tearDown(self) -> None:
        self.app.setProperty("dkl_force_quit", False)

    def test_app_quit_flag_skips_close_to_tray_choice(self) -> None:
        window = _FakeWindow()
        self.app.setProperty("dkl_force_quit", True)
        event = QCloseEvent()
        with mock.patch.object(main_window_module.lan_cache, "stop"):
            window.closeEvent(event)
        self.assertTrue(event.isAccepted())
        self.assertEqual(window.choice_shown, 0)
        self.assertTrue(window._force_quit)
        self.assertEqual(window.config.saved, 1)

    def test_normal_close_still_offers_background_choice(self) -> None:
        window = _FakeWindow()
        self.app.setProperty("dkl_force_quit", False)
        event = QCloseEvent()
        # 测试进程本身跑在 offscreen 下；这里模拟有桌面的正常启动路径。
        with mock.patch.dict(os.environ, {"QT_QPA_PLATFORM": ""}):
            window.closeEvent(event)
        self.assertFalse(event.isAccepted())
        self.assertEqual(window.choice_shown, 1)
        self.assertFalse(window._force_quit)


if __name__ == "__main__":
    unittest.main()
