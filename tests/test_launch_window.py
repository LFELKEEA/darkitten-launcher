"""游戏进程启动参数：不能把窗口连启动信息一起藏起来。"""

from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import launch as L  # noqa: E402
from darkitten import proc_tune  # noqa: E402


class _FakeProcess:
    pid = 4321
    stdout = None

    def wait(self) -> int:
        return 0


class GameStartupTests(unittest.TestCase):
    def test_game_process_keeps_its_window(self):
        captured: dict = {}

        def fake_popen(command, **kwargs):
            captured.update(kwargs)
            return _FakeProcess()

        plan = types.SimpleNamespace(
            command=["java", "-version"],
            cwd=".",
            env={},
            background_tune=False,
            auto_optimize=False,
        )
        process = L.GameProcess(plan)
        with mock.patch.object(L.subprocess, "Popen", side_effect=fake_popen):
            process._run()

        # SW_HIDE 会让 Java 8 + LWJGL 2 的窗口创建出来却一直不可见。
        self.assertIsNone(captured.get("startupinfo"))
        if sys.platform == "win32":
            self.assertEqual(captured.get("creationflags"), L.CREATE_NO_WINDOW)

    def test_reveal_hidden_window_ignores_bad_pid(self):
        self.assertFalse(proc_tune.reveal_hidden_window(0))


if __name__ == "__main__":
    unittest.main()
