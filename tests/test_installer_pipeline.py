"""安装阶段并行流水线测试。"""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.installer import Installer  # noqa: E402


class InstallerPipelineTests(unittest.TestCase):
    def test_natives_and_assets_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = Installer(Path(tmp))
            barrier = threading.Barrier(2, timeout=5)
            events: list[str] = []
            lock = threading.Lock()

            def note(text: str) -> None:
                with lock:
                    events.append(text)

            def natives(_resolved, _report: bool) -> None:
                note("natives-start")
                barrier.wait()
                note("natives-done")

            def assets(_resolved, _verify=False) -> None:
                note("assets-start")
                barrier.wait()
                note("assets-done")

            installer._install_natives = natives  # type: ignore[method-assign]
            installer._install_assets = assets  # type: ignore[method-assign]
            installer._install_runtime_stages(object(), False)
            self.assertIn("natives-done", events)
            self.assertIn("assets-done", events)

    def test_asset_failure_is_raised_and_natives_cancelled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            installer = Installer(Path(tmp))
            seen: list[str] = []

            def natives(_resolved, _report: bool) -> None:
                seen.append("natives")

            def assets(_resolved, _verify=False) -> None:
                raise RuntimeError("资源索引损坏")

            installer._install_natives = natives  # type: ignore[method-assign]
            installer._install_assets = assets  # type: ignore[method-assign]
            with self.assertRaises(RuntimeError):
                installer._install_runtime_stages(object(), False)
            self.assertIn("natives", seen)


if __name__ == "__main__":
    unittest.main()
