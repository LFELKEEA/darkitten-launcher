"""下载中心刷新优化相关回归测试（不显示窗口）。"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication, QSizePolicy  # noqa: E402

from darkitten.ui.download_center import (  # noqa: E402
    DownloadCenter,
    DownloadTask,
    DownloadTaskRow,
    DownloadTasksDialog,
    TopDownloadChip,
    TASK_RUNNING,
    TASK_SUCCESS,
)
from darkitten.ui.widgets import SegmentedControl  # noqa: E402


def app() -> QApplication:
    instance = QApplication.instance()
    return instance if instance is not None else QApplication([])


def make_task(task_id: int = 1, status: str = TASK_RUNNING) -> DownloadTask:
    return DownloadTask(
        id=task_id,
        title="测试内容",
        content_type="mod",
        source="modrinth",
        target=Path("C:/tmp/dkl-test"),
        status=status,
    )


class SegmentedControlPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = app()

    def test_height_is_not_stretched(self) -> None:
        control = SegmentedControl()
        control.add_item("内容", "content")
        control.add_item("下载源", "source")
        self.assertEqual(control.sizePolicy().verticalPolicy(), QSizePolicy.Fixed)


class DownloadTaskRowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = app()

    def test_row_constructs_and_updates_progress(self) -> None:
        task = make_task()
        row = DownloadTaskRow(task)
        self.assertEqual(row._status_drawn, TASK_RUNNING)
        task.progress = 37
        task.message = "下载中 37%"
        for _ in range(3):
            row.update_task(task)
        self.assertEqual(row.percent_label.text(), "37%")
        self.assertEqual(row.progress.value(), 37)
        self.assertEqual(row.status_badge.text(), "下载中")

    def test_status_change_refreshes_badge_and_buttons(self) -> None:
        task = make_task()
        row = DownloadTaskRow(task)
        task.status = TASK_SUCCESS
        task.progress = 100
        task.filename = "demo.jar"
        row.update_task(task)
        self.assertEqual(row.status_badge.text(), "已完成")
        self.assertFalse(row.cancel_btn.isVisibleTo(row))
        self.assertTrue(row.folder_btn.isVisibleTo(row))

    def test_export_button_only_for_imported_packs(self) -> None:
        # 直接下载的整合包文件：完成后只有打开目录，没有“打包带走”。
        task = make_task()
        task.content_type = "modpack"
        task.pack_mode = True
        task.status = TASK_SUCCESS
        task.filename = "demo.mrpack"
        row = DownloadTaskRow(task)
        row.update_task(task)
        self.assertFalse(row.export_btn.isVisibleTo(row))

        # 真正导入整合包的任务创建时带 pack_import 标记，完成后可再导出。
        imported = make_task(task_id=2)
        imported.content_type = "modpack"
        imported.pack_mode = True
        imported.metadata["pack_import"] = True
        row2 = DownloadTaskRow(imported)
        imported.status = TASK_SUCCESS
        imported.filename = "demo"
        row2.update_task(imported)
        self.assertTrue(row2.export_btn.isVisibleTo(row2))


class TopDownloadChipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = app()

    def test_running_task_keeps_width_and_updates_progress(self) -> None:
        chip = TopDownloadChip()
        task = make_task()
        for percent in (10, 20, 30):
            task.progress = percent
            chip._apply(task, running_count=1)
        self.assertEqual((chip.minimumWidth(), chip.maximumWidth()), (120, 196))
        self.assertEqual(chip.progress.value(), 30)
        self.assertEqual(chip._drawn_state, TASK_RUNNING)

    def test_compact_mode_overrides_active_width(self) -> None:
        chip = TopDownloadChip()
        chip._apply(make_task(), running_count=1)
        chip.set_compact(True)
        self.assertEqual((chip.minimumWidth(), chip.maximumWidth()), (48, 48))
        chip.set_compact(False)
        self.assertEqual((chip.minimumWidth(), chip.maximumWidth()), (120, 196))

    def test_idle_and_finished_states_reuse_cache(self) -> None:
        chip = TopDownloadChip()
        task = make_task()
        chip._apply(task, running_count=1)
        running_icon = chip._drawn_icon
        for _ in range(3):
            chip._apply(task, running_count=1)
        self.assertEqual(chip._drawn_icon, running_icon)
        chip._apply_idle()
        self.assertEqual(chip._drawn_state, "idle")
        self.assertEqual((chip.minimumWidth(), chip.maximumWidth()), (48, 48))
        task.status = TASK_SUCCESS
        chip._apply(task, running_count=0, final=True)
        self.assertNotEqual(chip._drawn_icon, running_icon)


class DownloadCenterThrottleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = app()

    def test_progress_emits_are_throttled_but_rows_stay_live(self) -> None:
        center = DownloadCenter(None)
        notified: list[int] = []
        progressed: list[int] = []
        center.tasks_changed.connect(lambda: notified.append(1))
        center.task_progress.connect(lambda _tid, pct, _msg: progressed.append(pct))
        task = make_task(task_id=7)
        center._tasks[task.id] = task
        center._order.append(task.id)
        with mock.patch(
            "darkitten.ui.download_center.time.monotonic",
            side_effect=[100.0, 100.1, 100.2, 100.6],
        ):
            for percent in (10, 20, 30, 40):
                center._on_progress(task.id, percent, f"进度 {percent}%")
        self.assertEqual(progressed, [10, 20, 30, 40])
        self.assertEqual(len(notified), 2)
        self.assertEqual(task.progress, 40)


class DownloadTasksStatsTextTests(unittest.TestCase):
    def test_traffic_text_shows_savings_and_hit_rate(self) -> None:
        text = DownloadTasksDialog._traffic_text(
            {
                "download_bytes": 320 * 1024 * 1024,
                "download_files": 12,
                "cache_bytes": 1024 * 1024 * 1024,
                "lan_bytes": 0,
                "local_bytes": 0,
                "retries": 2,
                "hit_rate": 0.7619,
                "cache_hit_rate": 0.5,
            }
        )
        self.assertIn("本次下载 320.0 MB（12 个文件）", text)
        self.assertIn("缓存复用 1.0 GB", text)
        self.assertIn("节省比例 76%", text)
        self.assertIn("命中率 50%", text)
        self.assertIn("重试 2 次", text)
        self.assertNotIn("局域网复用", text)

    def test_traffic_text_idle(self) -> None:
        text = DownloadTasksDialog._traffic_text({})
        self.assertIn("还没有联网下载", text)


if __name__ == "__main__":
    unittest.main()
