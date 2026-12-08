"""崩溃守护（supervisor）的单元测试，不启动真实子进程。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import supervisor  # noqa: E402


class ShouldSuperviseTests(unittest.TestCase):
    def test_normal_launch_is_supervised(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DKL_SUPERVISED", None)
            os.environ.pop("DKL_NO_SUPERVISOR", None)
            os.environ.pop("QT_QPA_PLATFORM", None)
            self.assertTrue(supervisor.should_supervise(["app.py"]))

    def test_child_and_escape_flags(self) -> None:
        self.assertFalse(supervisor.should_supervise(["app.py", supervisor.CHILD_FLAG]))
        self.assertFalse(supervisor.should_supervise(["app.py", "--screenshot", "a.png"]))
        self.assertFalse(supervisor.should_supervise(["app.py", "--debug"]))

    def test_environment_switch(self) -> None:
        with mock.patch.dict(os.environ, {"DKL_SUPERVISED": "1"}):
            self.assertFalse(supervisor.should_supervise(["app.py"]))
        with mock.patch.dict(os.environ, {"DKL_NO_SUPERVISOR": "1"}):
            self.assertFalse(supervisor.should_supervise(["app.py"]))

    def test_offscreen_is_not_supervised(self) -> None:
        with mock.patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}):
            self.assertFalse(supervisor.should_supervise(["app.py"]))


class ChildCommandTests(unittest.TestCase):
    def test_safe_boot_flag_is_appended_once(self) -> None:
        command = supervisor.child_command(True, ["app.py", "--foo"])
        self.assertEqual(command.count(supervisor.SAFE_FLAG), 1)
        self.assertIn("--foo", command)
        self.assertIn(supervisor.CHILD_FLAG, command)

    def test_control_flags_are_stripped(self) -> None:
        argv = [
            "app.py",
            supervisor.CHILD_FLAG,
            supervisor.SUPERVISE_FLAG,
            supervisor.SAFE_FLAG,
        ]
        command = supervisor.child_command(False, argv)
        # 控制标记只由守护进程自己加一次，传进来的副本全部丢掉。
        self.assertEqual(command.count(supervisor.CHILD_FLAG), 1)
        self.assertNotIn(supervisor.SUPERVISE_FLAG, command)
        self.assertNotIn(supervisor.SAFE_FLAG, command)


class StateFileTests(unittest.TestCase):
    def test_round_trip_and_corrupt_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_dir = Path(tmp)
            supervisor.write_state(log_dir, {"crashes": 2})
            self.assertEqual(supervisor.read_state(log_dir)["crashes"], 2)
            supervisor.state_path(log_dir).write_text("{broken", encoding="utf-8")
            self.assertEqual(supervisor.read_state(log_dir), {})


class RunLoopTests(unittest.TestCase):
    def _run_with(self, results, log_dir=None):
        log_dir = Path(log_dir or tempfile.mkdtemp())
        calls = []

        def fake_run(command, _log_dir):
            calls.append(command)
            return results.pop(0)

        with (
            mock.patch.object(supervisor, "_run_once", side_effect=fake_run),
            mock.patch.object(supervisor.time, "sleep"),
            mock.patch.object(supervisor, "_show_fatal") as fatal,
        ):
            code = supervisor.run(log_dir)
        return code, calls, log_dir, fatal

    def test_normal_exit_clears_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            supervisor.write_state(Path(tmp), {"crashes": 3})
            code, calls, log_dir, _fatal = self._run_with([(0, 5.0)], tmp)
            self.assertEqual(code, 0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(supervisor.read_state(log_dir)["crashes"], 0)

    def test_crash_restarts_and_switches_to_safe_boot(self) -> None:
        code, calls, log_dir, _fatal = self._run_with(
            [(1, 1.0), (1, 2.0), (0, 5.0)]
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 3)
        self.assertNotIn(supervisor.SAFE_FLAG, calls[0])
        self.assertNotIn(supervisor.SAFE_FLAG, calls[1])
        # 第二次崩溃后，第三次启动带安全启动标记。
        self.assertIn(supervisor.SAFE_FLAG, calls[2])

    def test_too_many_crashes_stops_and_reports(self) -> None:
        results = [(1, 1.0)] * (supervisor.MAX_CONSECUTIVE + 1)
        code, calls, _log_dir, fatal = self._run_with(results)
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), supervisor.MAX_CONSECUTIVE + 1)
        fatal.assert_called_once()

    def test_long_run_resets_counter(self) -> None:
        code, calls, log_dir, _fatal = self._run_with(
            [(1, supervisor.STABLE_RUN_SECONDS + 5), (0, 5.0)]
        )
        self.assertEqual(code, 0)
        # 第二次启动不应因为上一次的偶发崩溃而进入安全启动。
        self.assertNotIn(supervisor.SAFE_FLAG, calls[1])

    def test_state_file_is_json(self) -> None:
        _code, _calls, log_dir, _fatal = self._run_with([(1, 1.0), (0, 1.0)])
        data = json.loads(supervisor.state_path(log_dir).read_text(encoding="utf-8"))
        self.assertEqual(data["crashes"], 0)
        self.assertIn("updated", data)


if __name__ == "__main__":
    unittest.main()
