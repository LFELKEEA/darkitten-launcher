"""下载任务持久化与重启恢复测试。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QObject, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import darkitten.ui.download_center as download_center_module  # noqa: E402
from darkitten.ui.download_center import (  # noqa: E402
    DownloadCenter,
    TASK_PAUSED,
    TASK_RUNNING,
    TASK_SUCCESS,
)


def app() -> QApplication:
    instance = QApplication.instance()
    return instance if instance is not None else QApplication([])


class DummyMain(QObject):
    def log(self, line: str) -> None:
        pass


class FakeWorker(QObject):
    progress = Signal(int, str)
    finished = Signal(bool, str, str)
    log_line = Signal(str)

    def __init__(
        self,
        version,
        target,
        *,
        threads: int = 8,
        parent=None,
        source: str = "",
        metadata=None,
    ) -> None:
        super().__init__(parent)
        self.version = version
        self.target = Path(target)
        self.threads = threads
        self.source = source
        self.metadata = metadata
        self.started = 0
        self.cancelled = 0

    def start(self) -> None:
        self.started += 1

    def cancel(self) -> None:
        self.cancelled += 1


VERSION = {
    "id": "abc123",
    "project_id": "appleskin",
    "name": "AppleSkin 1.0",
    "version_number": "1.0",
    "files": [
        {
            "url": "https://example.invalid/appleskin.jar",
            "filename": "appleskin.jar",
            "size": 1024,
            "hashes": {"sha1": "0" * 40},
        }
    ],
}


class PersistenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = app()

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.target = self.root / "mods"
        self.target.mkdir()
        self.state = self.root / "resume.json"
        patcher = mock.patch.object(
            download_center_module, "ModDownloadWorker", FakeWorker
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def make_center(self) -> DownloadCenter:
        return DownloadCenter(DummyMain(), state_path=self.state)

    def start(self, center: DownloadCenter, **overrides):
        params = {
            "version": dict(VERSION),
            "target_dir": self.target,
            "threads": 8,
            "title": "AppleSkin",
            "content_type": "mod",
            "source": "modrinth",
            "metadata": {"project_id": "appleskin", "title": "AppleSkin"},
            "pack_mode": False,
        }
        params.update(overrides)
        return center.start_mod_download(**params)

    def test_task_written_to_disk(self) -> None:
        center = self.make_center()
        self.start(center)
        data = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], download_center_module.RESUME_VERSION)
        self.assertEqual(len(data["tasks"]), 1)
        entry = data["tasks"][0]
        self.assertEqual(entry["kind"], "mod")
        self.assertEqual(entry["version"]["id"], "abc123")
        self.assertEqual(entry["target"], str(self.target))
        self.assertEqual(entry["metadata"]["project_id"], "appleskin")

    def test_restore_creates_paused_task(self) -> None:
        center = self.make_center()
        task = self.start(center)
        center._on_progress(task.id, 37, "下载中")
        restarted = self.make_center()
        self.assertEqual(restarted.restore_resume_tasks(), 1)
        waiting = restarted.waiting_tasks()
        self.assertEqual(len(waiting), 1)
        restored = waiting[0]
        self.assertEqual(restored.status, TASK_PAUSED)
        self.assertEqual(restored.progress, 37)
        self.assertEqual(restored.title, "AppleSkin")
        self.assertIn("点击继续", restored.message)
        self.assertIsNotNone(restored.restart)

    def test_resume_after_restart_builds_worker(self) -> None:
        center = self.make_center()
        self.start(center)
        restarted = self.make_center()
        restarted.restore_resume_tasks()
        restored = restarted.waiting_tasks()[0]
        restarted.resume(restored.id)
        self.assertEqual(restored.status, TASK_RUNNING)
        self.assertEqual(restored.worker.started, 1)
        self.assertEqual(restored.worker.version["id"], "abc123")

    def test_finish_removes_entry(self) -> None:
        center = self.make_center()
        task = self.start(center)
        task.worker.finished.emit(True, "下载完成", "appleskin.jar")
        self.assertEqual(task.status, TASK_SUCCESS)
        self.assertFalse(self.state.exists())

    def test_cancel_removes_entry(self) -> None:
        center = self.make_center()
        task = self.start(center)
        center.cancel(task.id)
        task.worker.finished.emit(False, "下载已取消", "")
        self.assertFalse(self.state.exists())

    def test_missing_target_not_restored(self) -> None:
        center = self.make_center()
        self.start(center)
        self.target.rmdir()
        restarted = self.make_center()
        self.assertEqual(restarted.restore_resume_tasks(), 0)
        self.assertEqual(restarted.waiting_tasks(), [])

    def test_non_serializable_metadata_skipped(self) -> None:
        center = self.make_center()
        self.start(center, metadata={"bad": object()})
        self.assertFalse(self.state.exists())

    def test_start_worker_tasks_not_persisted(self) -> None:
        center = self.make_center()
        worker = FakeWorker({}, self.target)
        center.start_worker(
            worker,
            title="整合包",
            content_type="modpack",
            target=self.target,
        )
        self.assertFalse(self.state.exists())

    def test_restore_is_idempotent(self) -> None:
        center = self.make_center()
        self.start(center)
        restarted = self.make_center()
        self.assertEqual(restarted.restore_resume_tasks(), 1)
        self.assertEqual(restarted.restore_resume_tasks(), 0)

    def test_restore_keeps_more_than_fifty_tasks(self) -> None:
        """恢复不能截断：被丢掉的任务下次保存时会永久消失。"""
        entries = []
        for index in range(60):
            version = dict(VERSION)
            version["id"] = f"mod-{index}"
            entries.append(
                {
                    "kind": "mod",
                    "version": version,
                    "target": str(self.target),
                    "threads": 8,
                    "title": f"Mod {index}",
                    "content_type": "mod",
                    "source": "modrinth",
                    "metadata": {"index": index},
                    "pack_mode": False,
                    "progress": index % 100,
                }
            )
        self.state.write_text(
            json.dumps(
                {
                    "version": download_center_module.RESUME_VERSION,
                    "tasks": entries,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        restarted = self.make_center()
        self.assertEqual(restarted.restore_resume_tasks(), 60)
        self.assertEqual(len(restarted.waiting_tasks()), 60)
        # 再保存一次也不能把后 10 项吃掉。
        restarted._save_resume_tasks()
        saved = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["tasks"]), 60)


if __name__ == "__main__":
    unittest.main()
