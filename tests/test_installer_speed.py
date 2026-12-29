"""安装器当前速度与平均速度展示的测试。"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.installer import Installer  # noqa: E402


class InstallerSpeedTests(unittest.TestCase):
    def test_average_speed_uses_total_bytes_and_elapsed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = Installer(Path(tmp))
            installer._downloaded_bytes = 10 * 1024 * 1024
            installer._install_started = time.time() - 10
            self.assertEqual(installer.average_speed_text, "1.0 MB/s")

    def test_average_speed_needs_samples(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = Installer(Path(tmp))
            self.assertEqual(installer.average_speed_text, "")
            installer._downloaded_bytes = 1024
            self.assertEqual(installer.average_speed_text, "")

    def test_speed_text_units(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = Installer(Path(tmp))
            installer._speed = 2 * 1024 * 1024
            self.assertEqual(installer.speed_text, "2.0 MB/s")
            installer._speed = 500 * 1024
            self.assertEqual(installer.speed_text, "500 KB/s")


if __name__ == "__main__":
    unittest.main()
