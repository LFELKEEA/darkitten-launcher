"""下载中心队列、暂停与继续的离线测试。"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QObject, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from darkitten.ui.download_center import (  # noqa: E402
    DownloadCenter,
    TASK_CANCELLED,
    TASK_PAUSED,
    TASK_QUEUED,
    TASK_RUNNING,
    TASK_SUCCESS,
)


def app() -> QApplication:
    instance = QApplication.instance()
    return instance if instance is not None else QApplication([])


class DummyMain(QObject):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def log(self, line: str) -> None:
        self.lines.append(str(line))


class FakeWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(bool, str, str)
    log_line = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.started = 0
        self.cancelled = 0

    def start(self) -> None:
        self.started += 1

    def cancel(self) -> None:
        self.cancelled += 1


class QueueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = app()

    def setUp(self) -> None:
        self.center = DownloadCenter(DummyMain())
        self.workers: list[FakeWorker] = []

    def make_worker(self) -> FakeWorker:
        worker = FakeWorker()
        self.workers.append(worker)
        return worker

    def add(self, title: str, content_type: str = "modpack"):
        worker = self.make_worker()
        return self.center.start_worker(
            worker,
            title=title,
            content_type=content_type,
            target=Path("C:/tmp/dkl-queue"),
            restart=self.make_worker,
        )

    def test_heavy_tasks_wait_for_the_running_slot(self) -> None:
        first = self.add("整合包 A")
        second = self.add("整合包 B")
        self.assertEqual(first.status, TASK_RUNNING)
        self.assertEqual(second.status, TASK_QUEUED)
        self.assertEqual(self.center.queue_index(second.id), 0)
        self.assertEqual(self.workers[0].started, 1)
        self.assertEqual(self.workers[1].started, 0)

    def test_promote_pauses_running_task_and_starts_the_queued_one(self) -> None:
        first = self.add("整合包 A")
        second = self.add("整合包 B")
        self.center.promote(second.id)
        self.assertTrue(first.pause_requested)
        self.assertEqual(self.workers[0].cancelled, 1)
        # 旧任务真正退出前不会启动新任务，避免两张大网同时铺开。
        self.assertEqual(second.status, TASK_QUEUED)
        self.workers[0].finished.emit(False, "已取消", "")
        self.assertEqual(first.status, TASK_PAUSED)
        self.assertEqual(second.status, TASK_RUNNING)
        self.assertEqual(self.workers[1].started, 1)

    def test_pause_keeps_progress_and_resume_rebuilds_worker(self) -> None:
        task = self.add("Mod 下载", content_type="mod")
        first_worker = self.workers[0]
        self.center._on_progress(task.id, 42, "下载中 42%")
        self.center.pause(task.id)
        self.assertEqual(task.status, TASK_RUNNING)
        self.assertTrue(task.pause_requested)
        first_worker.finished.emit(False, "下载已取消", "")
        self.assertEqual(task.status, TASK_PAUSED)
        self.assertEqual(task.progress, 42)
        self.assertIn("保留", task.message)
        self.center.resume(task.id)
        self.assertEqual(task.status, TASK_RUNNING)
        self.assertEqual(first_worker.started, 1)
        self.assertEqual(self.workers[1].started, 1)
        self.workers[1].finished.emit(True, "下载完成", "demo.jar")
        self.assertEqual(task.status, TASK_SUCCESS)
        self.assertEqual(task.filename, "demo.jar")

    def test_queued_task_can_be_cancelled_and_cleared(self) -> None:
        first = self.add("整合包 A")
        second = self.add("整合包 B")
        finished: list[object] = []
        self.center.task_finished.connect(finished.append)
        self.center.cancel(second.id)
        self.assertEqual(second.status, TASK_CANCELLED)
        self.assertEqual(len(finished), 1)
        self.center.clear_finished()
        self.assertIsNone(self.center.task(second.id))
        self.assertIsNotNone(self.center.task(first.id))
        self.assertEqual(first.status, TASK_RUNNING)

    def test_move_up_reorders_only_queued_tasks(self) -> None:
        first = self.add("整合包 A")
        second = self.add("整合包 B")
        third = self.add("整合包 C")
        self.assertEqual(self.center.queue_index(second.id), 0)
        self.assertEqual(self.center.queue_index(third.id), 1)
        self.center.move_up(third.id)
        self.assertEqual(self.center.queue_index(third.id), 0)
        self.assertEqual(self.center.queue_index(second.id), 1)
        self.center.move_up(first.id)
        self.assertEqual(self.center.queue_index(third.id), 0)


if __name__ == "__main__":
    unittest.main()
