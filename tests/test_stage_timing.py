"""阶段计时日志的单元测试。"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.stage_timing import (  # noqa: E402
    StageEtaTracker,
    StageTimer,
    detect_stage,
    estimate_remaining,
    format_duration,
    format_eta,
    parse_stage_progress,
)


class FormatDurationTests(unittest.TestCase):
    def test_ranges(self) -> None:
        self.assertEqual(format_duration(0), "0 ms")
        self.assertEqual(format_duration(0.456), "456 ms")
        self.assertEqual(format_duration(2.34), "2.3 s")
        self.assertEqual(format_duration(65), "1m5s")
        self.assertEqual(format_duration(3725), "1h2m")
        self.assertEqual(format_duration(-5), "0 ms")


class FormatEtaTests(unittest.TestCase):
    def test_ranges(self) -> None:
        self.assertEqual(format_eta(0), "不到 1 秒")
        self.assertEqual(format_eta(12.4), "约 12 秒")
        self.assertEqual(format_eta(65), "约 1 分 5 秒")
        self.assertEqual(format_eta(3600), "约 1 小时")
        self.assertEqual(format_eta(3725), "约 1 小时 2 分")
        self.assertEqual(format_eta(-1), "不到 1 秒")


class EstimateRemainingTests(unittest.TestCase):
    def test_linear_progress(self) -> None:
        samples = [(0.0, 10.0), (5.0, 20.0), (10.0, 30.0)]
        result = estimate_remaining(samples, now=10.0)
        self.assertIsNotNone(result)
        low, high = result
        self.assertGreater(low, 0)
        self.assertGreaterEqual(high, low)
        self.assertLess(low, 60)

    def test_not_enough_span_or_progress(self) -> None:
        self.assertIsNone(estimate_remaining([]))
        self.assertIsNone(estimate_remaining([(0.0, 10.0)]))
        self.assertIsNone(
            estimate_remaining([(0.0, 10.0), (1.0, 12.0)], now=1.0)
        )
        self.assertIsNone(
            estimate_remaining([(0.0, 10.0), (6.0, 10.0)], now=6.0)
        )

    def test_finished_progress_has_no_eta(self) -> None:
        self.assertIsNone(
            estimate_remaining([(0.0, 90.0), (10.0, 100.0)], now=10.0)
        )

    def test_accelerating_progress_returns_range(self) -> None:
        samples = [(0.0, 0.0), (5.0, 5.0), (10.0, 10.0), (15.0, 40.0)]
        result = estimate_remaining(samples, now=15.0, window=30, recent=6)
        self.assertIsNotNone(result)
        low, high = result
        self.assertGreater(high, low)


class StageProgressTests(unittest.TestCase):
    def test_detect_stage_order(self) -> None:
        self.assertEqual(detect_stage("校验 mods/a.jar（3/10）"), "verify")
        self.assertEqual(detect_stage("解压自带文件（45%）"), "extract")
        self.assertEqual(detect_stage("从基础包放入 mods/a.jar（60%）"), "extract")
        self.assertEqual(detect_stage("复制 plugins/a.jar（3/10）"), "extract")
        self.assertEqual(detect_stage("导入 world/level.dat（5/10）"), "extract")
        self.assertEqual(detect_stage("打包 mods/a.jar（70%）"), "write")
        self.assertEqual(detect_stage("下载依赖库 3/10"), "download")
        self.assertEqual(detect_stage("安装完成"), "install")
        self.assertEqual(detect_stage("准备开始…"), "")

    def test_filename_does_not_change_stage_or_percent(self) -> None:
        # 阶段动词在第一个空格前，文件名里的关键词不能改变阶段判断。
        self.assertEqual(detect_stage("导入（5%） 校验/50% 存档.dat"), "extract")
        self.assertEqual(detect_stage("解压（8%） 下载/剩余.zip"), "extract")
        self.assertEqual(detect_stage("打包（9%） 安装/配置.ini"), "write")
        # 阶段百分比放在文件名前，文件名里的百分号不会先被读到。
        self.assertEqual(parse_stage_progress("导入（5%） 50% 校验.dat"), 5.0)

    def test_parse_percent_and_fraction(self) -> None:
        self.assertEqual(parse_stage_progress("校验 3/10"), 30.0)
        self.assertEqual(parse_stage_progress("解压 45%"), 45.0)
        self.assertAlmostEqual(parse_stage_progress("1.20.1 版本"), None)
        self.assertIsNone(parse_stage_progress("没有数字"))

    def test_stage_eta_uses_only_current_stage(self) -> None:
        tracker = StageEtaTracker()
        self.assertEqual(tracker.describe("校验 2/10", now=0.0), "")
        self.assertIn("校验剩余", tracker.describe("校验 4/10", now=5.0))
        note = tracker.describe("校验 6/10", now=10.0)
        self.assertIn("校验剩余", note)
        self.assertNotIn("下载剩余", note)

    def test_stage_change_resets_samples(self) -> None:
        tracker = StageEtaTracker()
        tracker.describe("下载 10/100", now=0.0)
        tracker.describe("下载 20/100", now=5.0)
        tracker.describe("校验 20/100", now=10.0)
        self.assertEqual(tracker.describe("校验 21/100", now=11.0), "")
        self.assertEqual(tracker.stage, "verify")

    def test_progress_rollback_clears_samples(self) -> None:
        tracker = StageEtaTracker()
        tracker.describe("解压 40%", now=0.0)
        tracker.describe("解压 50%", now=5.0)
        tracker.describe("解压 5%", now=10.0)
        self.assertEqual(tracker.describe("解压 6%", now=11.0), "")
        self.assertIn("解压剩余", tracker.describe("解压 7%", now=15.0))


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
