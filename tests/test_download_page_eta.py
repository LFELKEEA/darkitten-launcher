"""安装页“总剩余”ETA 的阶段边界测试，不创建真实窗口。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.stage_timing import StageEtaTracker  # noqa: E402
from darkitten.ui.pages import download as download_page_module  # noqa: E402
from darkitten.ui.pages.download import DownloadPage  # noqa: E402


class _FakeWidget:
    def __init__(self) -> None:
        self.value: int | None = None
        self.text = ""

    def setValue(self, value: int) -> None:  # noqa: N802
        self.value = int(value)

    def setText(self, text: str) -> None:  # noqa: N802
        self.text = str(text)


def _page() -> SimpleNamespace:
    return SimpleNamespace(
        progress=_FakeWidget(),
        progress_text=_FakeWidget(),
        speed_text=_FakeWidget(),
        _progress_samples=[],
        _stage_eta=StageEtaTracker(),
        main=SimpleNamespace(install_worker=None),
    )


class InstallEtaTests(unittest.TestCase):
    def test_stage_switch_resets_total_samples(self) -> None:
        page = _page()
        clock = [100.0]
        with mock.patch.object(
            download_page_module.time, "monotonic", lambda: clock[0]
        ):
            DownloadPage._on_install_progress(
                page, 10, "下载 client.jar（10%）"
            )
            clock[0] = 105.0
            DownloadPage._on_install_progress(
                page, 20, "下载 client.jar（20%）"
            )
            self.assertEqual(len(page._progress_samples), 2)

            clock[0] = 106.0
            DownloadPage._on_install_progress(page, 36, "解压 assets（5%）")
            # 阶段切换后只保留新阶段的一条样本，不再拿下载阶段斜率
            # 推算解压阶段的总剩余。
            self.assertEqual(page._progress_samples, [(106.0, 36.0)])
            self.assertNotIn("总剩余", page.speed_text.text)

            clock[0] = 112.0
            DownloadPage._on_install_progress(page, 40, "解压 assets（10%）")
            self.assertEqual(len(page._progress_samples), 2)

    def test_progress_rollback_resets_total_samples(self) -> None:
        page = _page()
        clock = [200.0]
        with mock.patch.object(
            download_page_module.time, "monotonic", lambda: clock[0]
        ):
            DownloadPage._on_install_progress(page, 30, "下载 a（30%）")
            clock[0] = 205.0
            DownloadPage._on_install_progress(page, 50, "下载 a（50%）")
            self.assertEqual(len(page._progress_samples), 2)

            clock[0] = 206.0
            DownloadPage._on_install_progress(page, 40, "下载 a（40%）")
            self.assertEqual(page._progress_samples, [(206.0, 40.0)])


if __name__ == "__main__":
    unittest.main()
