"""优化方案后台构建：结果与异常通过信号回传，不阻塞界面。"""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtTest import QSignalSpy  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from darkitten.workers import PlanWorker  # noqa: E402


class PlanWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def _wait_for(self, spy: QSignalSpy, timeout: float = 3.0) -> bool:
        """跨线程信号是排队投递的，等事件循环把它送进 spy。"""
        deadline = time.monotonic() + timeout
        while spy.count() == 0 and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.01)
        return spy.count() > 0

    def test_finished_signal_carries_payload(self) -> None:
        worker = PlanWorker(lambda: ("plan", 42))
        spy = QSignalSpy(worker.finished)
        worker.start()
        self.assertTrue(self._wait_for(spy))
        self.assertEqual(spy.at(0)[0], ("plan", 42))

    def test_failed_signal_carries_message(self) -> None:
        def boom():
            raise RuntimeError("探测失败")

        worker = PlanWorker(boom)
        spy = QSignalSpy(worker.failed)
        worker.start()
        self.assertTrue(self._wait_for(spy))
        self.assertEqual(spy.at(0)[0], "探测失败")


if __name__ == "__main__":
    unittest.main()
