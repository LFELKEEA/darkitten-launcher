from __future__ import annotations

import ctypes
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app  # noqa: E402

APP_ID = "LFELKEEA.DarkittenLauncher"


class AppIdentityTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "仅 Windows 需要显式 AppUserModelID")
    def test_sets_explicit_app_user_model_id(self) -> None:
        app._set_windows_app_id()
        shell32 = ctypes.windll.shell32
        shell32.GetCurrentProcessExplicitAppUserModelID.argtypes = [
            ctypes.POINTER(ctypes.c_wchar_p)
        ]
        shell32.GetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        current = ctypes.c_wchar_p()
        result = shell32.GetCurrentProcessExplicitAppUserModelID(
            ctypes.byref(current)
        )
        self.assertEqual(result, 0)
        self.assertEqual(current.value, APP_ID)

    def test_repeated_calls_are_safe(self) -> None:
        # 重复调用不抛异常，避免影响启动流程。
        app._set_windows_app_id()
        app._set_windows_app_id()


if __name__ == "__main__":
    unittest.main()
