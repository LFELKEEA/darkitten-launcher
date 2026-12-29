"""Paper 启动缓存并行预下载的离线测试。"""

from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import servers  # noqa: E402
from darkitten.loaders import InstallCancelled  # noqa: E402


class PaperPreseedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        patcher = mock.patch.object(servers, "SERVERS_DIR", self.base)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.info = servers.ServerInfo(
            folder="paper-test",
            name="测试服",
            kind="paper",
            mc_version="1.21.1",
        )
        self.info.path.mkdir(parents=True)
        self.cache_dir = self.info.path / "cache"
        self.contexts = [
            (f"{index:064x}", f"https://example.test/{index}", f"file{index}.jar")
            for index in range(1, 4)
        ]
        self.digest_by_name = {
            filename: digest for digest, _url, filename in self.contexts
        }
        patcher = mock.patch.object(
            servers,
            "_paper_download_contexts",
            return_value=self.contexts,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            servers, "_sha256_file", side_effect=self._sha256
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.logs: list[str] = []
        self.progress: list[tuple[int, str]] = []

    def _sha256(self, path: Path) -> str:
        return self.digest_by_name.get(Path(path).name, "")

    def _run(self, cancel_event=None) -> None:
        servers._preseed_paper_cache(
            self.info,
            self.base / "paper.jar",
            progress_cb=lambda value, text: self.progress.append((value, text)),
            log_cb=self.logs.append,
            cancel_event=cancel_event,
        )

    def test_downloads_run_in_parallel(self) -> None:
        active = 0
        peak = 0
        lock = threading.Lock()

        def fake_download(urls, dest, *, label="", cancel_event=None):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.06)
            Path(dest).write_bytes(b"x")
            with lock:
                active -= 1
            return True

        with mock.patch.object(servers, "_download", fake_download):
            self._run()

        self.assertGreaterEqual(peak, 2)
        for _digest, _url, filename in self.contexts:
            self.assertTrue((self.cache_dir / filename).is_file())
        self.assertEqual(self.progress[-1][0], 97)

    def test_valid_cache_is_reused(self) -> None:
        self.cache_dir.mkdir(parents=True)
        (self.cache_dir / "file1.jar").write_bytes(b"cached")
        called: list[str] = []

        def fake_download(urls, dest, *, label="", cancel_event=None):
            called.append(Path(dest).name)
            Path(dest).write_bytes(b"x")
            return True

        with mock.patch.object(servers, "_download", fake_download):
            self._run()

        self.assertNotIn("file1.jar", called)
        self.assertEqual(sorted(called), ["file2.jar", "file3.jar"])

    def test_failed_file_does_not_block_others(self) -> None:
        def fake_download(urls, dest, *, label="", cancel_event=None):
            if Path(dest).name == "file2.jar":
                raise RuntimeError("线路挂了")
            Path(dest).write_bytes(b"x")
            return True

        with mock.patch.object(servers, "_download", fake_download):
            self._run()

        self.assertTrue((self.cache_dir / "file1.jar").is_file())
        self.assertFalse((self.cache_dir / "file2.jar").exists())
        self.assertTrue((self.cache_dir / "file3.jar").is_file())
        self.assertTrue(
            any("无法预下载" in line for line in self.logs)
        )

    def test_cancel_propagates(self) -> None:
        event = threading.Event()

        def fake_download(urls, dest, *, label="", cancel_event=None):
            event.set()
            raise InstallCancelled()

        with mock.patch.object(servers, "_download", fake_download):
            with self.assertRaises(InstallCancelled):
                self._run(cancel_event=event)

    def test_file_limit_is_kept(self) -> None:
        self.contexts.extend(
            (f"{index:064x}", f"https://example.test/{index}", f"file{index}.jar")
            for index in range(4, 7)
        )
        self.digest_by_name.update(
            {filename: digest for digest, _url, filename in self.contexts}
        )
        called: list[str] = []

        def fake_download(urls, dest, *, label="", cancel_event=None):
            called.append(Path(dest).name)
            Path(dest).write_bytes(b"x")
            return True

        with mock.patch.object(servers, "_download", fake_download):
            self._run()

        self.assertEqual(len(called), servers.PAPER_PRESEED_MAX_FILES)
        self.assertTrue(
            any("超过 4 个文件" in line for line in self.logs)
        )


if __name__ == "__main__":
    unittest.main()
