from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import server_pack, servers  # noqa: E402
from darkitten.server_pack import (  # noqa: E402
    export_server,
    import_server_pack,
)
from darkitten.servers import ServerInfo  # noqa: E402


def make_server(root: Path, name: str = "Srv") -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "server.jar").write_bytes(b"not-a-real-jar")
    (folder / "eula.txt").write_text("eula=true\n", encoding="utf-8")
    (folder / "server.properties").write_text(
        "server-port=25565\nonline-mode=false\n", encoding="utf-8"
    )
    (folder / "world").mkdir()
    (folder / "world" / "level.dat").write_bytes(b"level")
    return folder


class ServerPackExportTests(unittest.TestCase):
    def test_failed_replace_keeps_previous_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            servers_dir = root / "servers"
            make_server(servers_dir, "Srv")
            info = ServerInfo(
                folder="Srv", name="Srv", kind="paper", mc_version="1.21.1"
            )
            destination = root / "backup.zip"
            destination.write_bytes(b"previous-backup")

            with mock.patch.object(
                servers, "SERVERS_DIR", servers_dir
            ), mock.patch.object(
                server_pack.os,
                "replace",
                side_effect=OSError("目标被占用"),
            ):
                with self.assertRaises(OSError):
                    export_server(info, destination)

            self.assertEqual(destination.read_bytes(), b"previous-backup")
            self.assertFalse(
                destination.with_name(destination.name + ".part").exists()
            )

    def test_export_overwrites_existing_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            servers_dir = root / "servers"
            make_server(servers_dir, "Srv")
            info = ServerInfo(
                folder="Srv", name="Srv", kind="paper", mc_version="1.21.1"
            )
            destination = root / "backup.zip"
            destination.write_bytes(b"previous-backup")
            with mock.patch.object(servers, "SERVERS_DIR", servers_dir):
                export_server(info, destination)
            self.assertTrue(destination.is_file())
            self.assertGreater(destination.stat().st_size, len(b"previous-backup"))


class ServerPackImportTests(unittest.TestCase):
    def test_concurrent_imports_get_separate_staging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            servers_dir = root / "servers"
            source_a = make_server(root / "src", "A")
            source_b = make_server(root / "src", "B")
            barrier = threading.Barrier(2, timeout=10)
            seen: list[Path] = []
            real_copy = server_pack._copy_folder

            def copy_folder(source, staging, files, total_bytes, progress, cancel):
                seen.append(Path(staging))
                barrier.wait()
                if not Path(staging).is_dir():
                    raise AssertionError("暂存目录被另一次导入清理了")
                real_copy(source, staging, files, total_bytes, progress, cancel)

            results: list[tuple[str, object]] = []

            def run(source: Path, name: str) -> None:
                try:
                    folder = import_server_pack(
                        source, name=name, servers_dir=servers_dir
                    )
                    results.append((folder, None))
                except Exception as exc:  # pragma: no cover - 失败时给测试看
                    results.append(("", exc))

            with mock.patch.object(
                server_pack, "_copy_folder", side_effect=copy_folder
            ):
                threads = [
                    threading.Thread(target=run, args=(source_a, "ImportA")),
                    threading.Thread(target=run, args=(source_b, "ImportB")),
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=20)

            errors = [error for _folder, error in results if error is not None]
            self.assertEqual(errors, [])
            self.assertEqual(len(seen), 2)
            self.assertEqual(len({str(path) for path in seen}), 2)
            self.assertFalse(
                any(servers_dir.glob(".import-*")),
                "导入结束后不应留下暂存目录",
            )
            for folder in ("ImportA", "ImportB"):
                self.assertTrue((servers_dir / folder / "eula.txt").is_file())


if __name__ == "__main__":
    unittest.main()
