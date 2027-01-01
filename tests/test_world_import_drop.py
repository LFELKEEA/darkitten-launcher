"""拖入存档的识别与分流测试（离屏运行）。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten.world_import import expand_world_drops, is_world_source  # noqa: E402


def _world_folder(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "level.dat").write_bytes(b"dummy")
    (path / "region").mkdir(exist_ok=True)
    return path


def _world_zip(path: Path, root: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    prefix = root + "/" if root else ""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(prefix + "level.dat", b"dummy")
        zf.writestr(prefix + "region/r.0.0.mca", b"dummy")
    return path


class IsWorldSourceTests(unittest.TestCase):
    def test_world_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertTrue(is_world_source(_world_folder(root / "world")))

    def test_wrapper_folder_with_single_world(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _world_folder(root / "wrapper" / "world")
            self.assertTrue(is_world_source(root / "wrapper"))

    def test_full_game_folder_is_not_a_world(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _world_folder(root / "game" / "saves" / "world")
            self.assertFalse(is_world_source(root / "game"))

    def test_world_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertTrue(is_world_source(_world_zip(root / "world.zip")))
            self.assertTrue(
                is_world_source(_world_zip(root / "wrapped.zip", "MyWorld"))
            )

    def test_version_zip_with_saves_is_not_a_world(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "version.zip"
            with zipfile.ZipFile(path, "w") as zf:
                zf.writestr("1.21.1/1.21.1.json", "{}")
                zf.writestr("1.21.1/saves/old/level.dat", b"dummy")
            self.assertFalse(is_world_source(path))

    def test_broken_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "bad.zip"
            bad.write_bytes(b"not a zip")
            self.assertFalse(is_world_source(bad))
            self.assertFalse(is_world_source(root / "missing"))


class ExpandWorldDropsTests(unittest.TestCase):
    """整个 saves 拖进来时，里面的每个世界都要能单独导入。"""

    def test_saves_folder_is_split_into_worlds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            saves = Path(tmp) / "saves"
            _world_folder(saves / "Beta")
            _world_folder(saves / "Alpha")
            _world_folder(saves / "Alpha.bak-20260101")
            self.assertTrue(is_world_source(saves))
            names = [path.name for path in expand_world_drops([saves])]
            self.assertEqual(names, ["Alpha", "Beta"])

    def test_single_wrapper_folder_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wrapper = Path(tmp) / "wrapper"
            _world_folder(wrapper / "OnlyWorld")
            self.assertEqual(expand_world_drops([wrapper]), [wrapper])

    def test_single_world_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            world = _world_folder(Path(tmp) / "Solo")
            self.assertEqual(expand_world_drops([world]), [world])

    def test_mixed_paths_keep_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            saves = root / "saves"
            _world_folder(saves / "One")
            _world_folder(saves / "Two")
            world = _world_folder(root / "Solo")
            self.assertEqual(
                [path.name for path in expand_world_drops([world, saves])],
                ["Solo", "One", "Two"],
            )


class DropRoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from PySide6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def test_world_and_content_are_split(self) -> None:
        from darkitten.ui.main_window import MainWindow

        class _FakeMain:
            install_active = False
            launch_active = False

            def __init__(self) -> None:
                self.calls: list[tuple[str, list[str]]] = []
                self.toasts: list[str] = []

            def toast(self, text: str, kind: str = "info") -> None:
                self.toasts.append(text)

            def open_world_import_drop(self, paths) -> None:
                self.calls.append(("world", [p.name for p in paths]))

            def open_local_import(self, paths) -> None:
                self.calls.append(("local", [p.name for p in paths]))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            world = _world_folder(root / "MyWorld")
            mod = root / "sakura.jar"
            mod.write_bytes(b"jar")
            fake = _FakeMain()
            MainWindow._handle_dropped_archives(fake, [world, mod])
            self.assertEqual(
                fake.calls,
                [("world", ["MyWorld"]), ("local", ["sakura.jar"])],
            )

    def test_busy_drop_is_ignored(self) -> None:
        from darkitten.ui.main_window import MainWindow

        class _FakeMain:
            install_active = True
            launch_active = False

            def __init__(self) -> None:
                self.calls = []
                self.toasts = []

            def toast(self, text: str, kind: str = "info") -> None:
                self.toasts.append(text)

            def open_world_import_drop(self, paths) -> None:
                self.calls.append(paths)

            def open_local_import(self, paths) -> None:
                self.calls.append(paths)

        fake = _FakeMain()
        MainWindow._handle_dropped_archives(fake, [Path("whatever.zip")])
        self.assertEqual(fake.calls, [])
        self.assertTrue(fake.toasts)


if __name__ == "__main__":
    unittest.main()
