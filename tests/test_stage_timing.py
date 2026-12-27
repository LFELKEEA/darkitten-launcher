"""阶段计时日志的单元测试。"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.stage_timing import StageTimer, format_duration  # noqa: E402


class FormatDurationTests(unittest.TestCase):
    def test_ranges(self) -> None:
        self.assertEqual(format_duration(0), "0 ms")
        self.assertEqual(format_duration(0.456), "456 ms")
        self.assertEqual(format_duration(2.34), "2.3 s")
        self.assertEqual(format_duration(65), "1m5s")
        self.assertEqual(format_duration(3725), "1h2m")
        self.assertEqual(format_duration(-5), "0 ms")


class StageTimerTests(unittest.TestCase):
    def test_marks_and_summary(self) -> None:
        lines: list[str] = []
        timer = StageTimer(lines.append, "测试导入")
        timer.mark("解压")
        timer.add("文件传输(并行)", 1.25)
        timer.mark("安装")
        summary = timer.summary()
        self.assertIn("解压", summary)
        self.assertIn("文件传输(并行) 1.2 s", summary)
        self.assertIn("安装", summary)
        timer.log_summary("下载 3 · 复用 1")
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("测试导入阶段耗时："))
        self.assertIn("下载 3 · 复用 1", lines[0])
        self.assertGreaterEqual(timer.total(), 0.0)

    def test_mark_can_log_immediately(self) -> None:
        lines: list[str] = []
        timer = StageTimer(lines.append, "X")
        time.sleep(0.01)
        timer.mark("元数据", log_line=True)
        self.assertEqual(len(lines), 1)
        self.assertIn("元数据完成", lines[0])

    def test_without_marks_prints_nothing(self) -> None:
        lines: list[str] = []
        StageTimer(lines.append).log_summary("x")
        self.assertEqual(lines, [])


if __name__ == "__main__":
    unittest.main()
