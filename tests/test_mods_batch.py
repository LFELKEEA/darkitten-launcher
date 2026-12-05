"""模组批量选择与批量删除的行为测试。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

import darkitten.workers as workers_mod  # noqa: E402
from darkitten.mods import list_mods, mods_dir_signature  # noqa: E402
from darkitten.ui.pages import mods as mods_page  # noqa: E402
from darkitten.workers import BatchDeleteWorker, ModListScanWorker  # noqa: E402

APP = QApplication.instance() or QApplication([])


class _FakeMain:
    game_running = False
    _running_version = ""
    selected_version = "1.21.4"
    version_isolation = True

    def __init__(self) -> None:
        self.toasts: list[tuple[str, str]] = []

    def toast(self, text: str, kind: str = "info") -> None:
        self.toasts.append((text, kind))


class BatchSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.mods_dir = Path(self.tmp.name)
        for name in ("alpha.jar", "beta.jar", "gamma.jar"):
            (self.mods_dir / name).write_bytes(b"PK\x03\x04dummy")
        self.page = mods_page.ModsPage.__new__(mods_page.ModsPage)
        self.page.main = _FakeMain()
        self.page._mods = list_mods(self.mods_dir)
        self.page._rows = []
        self.page._selected = set()
        self.page._select_mode = False
        self.page._batch_worker = None

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_selected_mods_filters_by_filename(self):
        self.page._selected = {"alpha.jar", "gamma.jar"}
        picked = {m.filename for m in self.page._selected_mods()}
        self.assertEqual(picked, {"alpha.jar", "gamma.jar"})

    def test_selected_mods_ignores_vanished_files(self):
        self.page._selected = {"alpha.jar", "ghost.jar"}
        picked = {m.filename for m in self.page._selected_mods()}
        self.assertEqual(picked, {"alpha.jar"})

    def test_row_checkbox_hidden_until_selectable(self):
        row = mods_page.ModRow(self.page._mods[0])
        self.assertFalse(row.check.isVisible())
        row.set_selectable(True)
        row.check.setChecked(True)
        self.assertTrue(row.check.isChecked())
        row.set_selectable(False)
        self.assertFalse(row.check.isChecked())

    def test_row_emits_selection_signal(self):
        mod = self.page._mods[0]
        row = mods_page.ModRow(mod)
        seen: list[tuple[str, bool]] = []
        row.selection_changed.connect(lambda m, c: seen.append((m.filename, c)))
        row.set_selectable(True)
        row.check.setChecked(True)
        self.assertEqual(seen, [(mod.filename, True)])


class ModsScanCachingTests(unittest.TestCase):
    """目录签名用于判断能否复用上次扫描结果，避免切页时反复读 jar。"""

    def test_signature_changes_when_mods_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            mods_dir = Path(tmp)
            (mods_dir / "alpha.jar").write_bytes(b"A")
            before = mods_dir_signature(mods_dir)
            (mods_dir / "alpha.jar").write_bytes(b"AB")
            after = mods_dir_signature(mods_dir)
            self.assertNotEqual(before, after)

    def test_list_mods_returns_fresh_after_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            mods_dir = Path(tmp)
            (mods_dir / "alpha.jar").write_bytes(b"A")
            self.assertEqual([m.filename for m in list_mods(mods_dir)], ["alpha.jar"])
            (mods_dir / "beta.jar").write_bytes(b"B")
            self.assertEqual(
                [m.filename for m in list_mods(mods_dir)],
                ["alpha.jar", "beta.jar"],
            )

    def test_scan_worker_reports_mods_and_stamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            mods_dir = Path(tmp)
            (mods_dir / "alpha.jar").write_bytes(b"A")
            result: list[tuple] = []
            worker = ModListScanWorker(mods_dir)
            worker.finished.connect(
                lambda mods, stamp, path, error: result.append(
                    (mods, stamp, path, error)
                )
            )
            worker._run()
            self.assertEqual(len(result), 1)
            mods, stamp, path, error = result[0]
            self.assertEqual([m.filename for m in mods], ["alpha.jar"])
            self.assertEqual(stamp, mods_dir_signature(mods_dir))
            self.assertEqual(Path(path), mods_dir)
            self.assertEqual(error, "")


class BatchDeleteWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._original = workers_mod.recycle_path

    def tearDown(self) -> None:
        workers_mod.recycle_path = self._original

    def test_worker_deletes_all_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for name in ("a.jar", "b.jar"):
                path = Path(tmp) / name
                path.write_bytes(b"x")
                paths.append(path)
            workers_mod.recycle_path = lambda p: p.unlink()
            result: list[tuple[list, list]] = []
            worker = BatchDeleteWorker(paths)
            worker.finished.connect(lambda d, f: result.append((d, f)))
            worker._run()
            self.assertEqual(len(result), 1)
            done, failed = result[0]
            self.assertEqual({Path(p).name for p in done}, {"a.jar", "b.jar"})
            self.assertEqual(failed, [])

    def test_worker_keeps_going_after_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.jar"
            good.write_bytes(b"x")
            bad = Path(tmp) / "bad.jar"
            bad.write_bytes(b"x")

            def flaky(path):
                if Path(path).name == "bad.jar":
                    raise OSError("文件被占用")

            workers_mod.recycle_path = flaky
            result: list[tuple[list, list]] = []
            worker = BatchDeleteWorker([bad, good])
            worker.finished.connect(lambda d, f: result.append((d, f)))
            worker._run()
            done, failed = result[0]
            self.assertEqual([Path(p).name for p in done], ["good.jar"])
            self.assertEqual([Path(p).name for p, _ in failed], ["bad.jar"])

    def test_worker_skips_missing_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "gone.jar"
            workers_mod.recycle_path = lambda p: (_ for _ in ()).throw(
                AssertionError("不应该对不存在的文件调用回收")
            )
            result: list[tuple[list, list]] = []
            worker = BatchDeleteWorker([missing])
            worker.finished.connect(lambda d, f: result.append((d, f)))
            worker._run()
            done, failed = result[0]
            self.assertEqual(done, [])
            self.assertEqual(failed, [])


if __name__ == "__main__":
    unittest.main()
