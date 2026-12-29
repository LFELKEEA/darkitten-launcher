from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import workers  # noqa: E402
from darkitten.packs import PackOptions  # noqa: E402


class FakeInstaller:
    def __init__(self, game_dir, **kwargs) -> None:
        self.game_dir = Path(game_dir)
        self.kwargs = kwargs
        self.calls: list[tuple[str, bool, bool]] = []

    def install(self, version_id, verify=False, check_assets=True) -> None:
        self.calls.append((version_id, verify, check_assets))


class PackExportRepairTests(unittest.TestCase):
    def test_repair_runs_before_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            game.mkdir()
            output = root / "out.dklpack"
            order: list[str] = []

            class Installer(FakeInstaller):
                def install(self, version_id, verify=False, check_assets=True):
                    order.append("install")
                    super().install(version_id, verify, check_assets)

            def fake_export(*args, **kwargs):
                order.append("export")
                Path(kwargs["output_path"] if "output_path" in kwargs else args[2]).write_bytes(b"pack")
                return args[2]

            results: list[tuple[bool, str, str]] = []
            with mock.patch.object(workers, "Installer", Installer), mock.patch.object(
                workers, "export_pack", side_effect=fake_export
            ):
                worker = workers.PackExportWorker(
                    game,
                    "Test",
                    output,
                    options=PackOptions(),
                    repair_missing=True,
                    source="auto",
                    threads=4,
                )
                worker.finished.connect(
                    lambda ok, message, path: results.append((ok, message, path))
                )
                worker._run()

            self.assertEqual(order, ["install", "export"])
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0][0])

    def test_without_repair_skips_installer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            game.mkdir()
            output = root / "out.dklpack"
            order: list[str] = []

            class Installer(FakeInstaller):
                def install(self, version_id, verify=False, check_assets=True):
                    order.append("install")

            def fake_export(*args, **kwargs):
                order.append("export")
                return args[2]

            with mock.patch.object(workers, "Installer", Installer), mock.patch.object(
                workers, "export_pack", side_effect=fake_export
            ):
                worker = workers.PackExportWorker(
                    game, "Test", output, options=PackOptions()
                )
                worker._run()

            self.assertEqual(order, ["export"])


if __name__ == "__main__":
    unittest.main()
