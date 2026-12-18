"""Modrinth 文件下载：已有文件校验、连接数策略与单流重试。"""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import modrinth  # noqa: E402
from darkitten.downloader import DownloadCancelled, TransferError  # noqa: E402

PAYLOAD = b"fake-mod-jar-payload" * 64
SHA1 = hashlib.sha1(PAYLOAD).hexdigest()
FILENAME = "example-mod-1.0.jar"


def _version(sha1: str = SHA1, size: int | None = None) -> dict:
    return {
        "id": "version-1",
        "files": [
            {
                "primary": True,
                "url": "https://cdn.example.invalid/example-mod-1.0.jar",
                "filename": FILENAME,
                "size": len(PAYLOAD) if size is None else size,
                "hashes": {"sha1": sha1},
            }
        ],
    }


class ModConnectionsTests(unittest.TestCase):
    def test_small_mods_use_single_stream(self) -> None:
        self.assertEqual(modrinth._mod_connections(2 * 1024 * 1024, 64), 1)
        self.assertEqual(modrinth._mod_connections(0, 64), 1)

    def test_connections_grow_with_file_size(self) -> None:
        self.assertEqual(modrinth._mod_connections(8 * 1024 * 1024, 64), 2)
        self.assertEqual(modrinth._mod_connections(32 * 1024 * 1024, 64), 4)
        self.assertEqual(modrinth._mod_connections(128 * 1024 * 1024, 64), 8)

    def test_user_thread_setting_is_respected(self) -> None:
        self.assertEqual(modrinth._mod_connections(8 * 1024 * 1024, 1), 1)
        self.assertEqual(modrinth._mod_connections(32 * 1024 * 1024, 3), 3)


class DownloadModFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.mods_dir = Path(self._temp.name) / "mods"
        self.dest = self.mods_dir / FILENAME

    def test_valid_existing_file_is_reused(self) -> None:
        self.mods_dir.mkdir(parents=True)
        self.dest.write_bytes(PAYLOAD)
        with mock.patch.object(modrinth, "download_to_file") as download:
            path = modrinth.download_mod_file(_version(), self.mods_dir)
        self.assertEqual(path, self.dest)
        download.assert_not_called()

    def test_corrupt_existing_file_is_redownloaded(self) -> None:
        self.mods_dir.mkdir(parents=True)
        # 大小一致但内容损坏：旧实现会直接信任，导致游戏里加载失败。
        self.dest.write_bytes(b"\0" * len(PAYLOAD))

        def fake_download(url, dest, **kwargs):
            Path(dest).write_bytes(PAYLOAD)
            return len(PAYLOAD)

        with mock.patch.object(
            modrinth, "download_to_file", side_effect=fake_download
        ) as download:
            path = modrinth.download_mod_file(_version(), self.mods_dir)
        self.assertEqual(path, self.dest)
        self.assertEqual(self.dest.read_bytes(), PAYLOAD)
        download.assert_called_once()

    def test_size_mismatch_is_redownloaded(self) -> None:
        self.mods_dir.mkdir(parents=True)
        self.dest.write_bytes(b"short")

        def fake_download(url, dest, **kwargs):
            Path(dest).write_bytes(PAYLOAD)
            return len(PAYLOAD)

        with mock.patch.object(
            modrinth, "download_to_file", side_effect=fake_download
        ):
            modrinth.download_mod_file(_version(), self.mods_dir)
        self.assertEqual(self.dest.read_bytes(), PAYLOAD)

    def test_first_failure_retries_with_single_connection(self) -> None:
        calls: list[dict] = []

        def fake_download(url, dest, **kwargs):
            calls.append(dict(kwargs))
            if len(calls) == 1:
                raise TransferError("连接被重置")
            Path(dest).write_bytes(PAYLOAD)
            return len(PAYLOAD)

        with mock.patch.object(
            modrinth, "download_to_file", side_effect=fake_download
        ), mock.patch.object(modrinth.time, "sleep", lambda *_: None):
            path = modrinth.download_mod_file(
                _version(size=32 * 1024 * 1024), self.mods_dir
            )
        self.assertEqual(path, self.dest)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["connections"], 4)
        # 第二次强制单流，绕开被 CDN 限速的多连接分段。
        self.assertEqual(calls[1]["connections"], 1)

    def test_cancel_is_not_retried(self) -> None:
        with mock.patch.object(
            modrinth,
            "download_to_file",
            side_effect=DownloadCancelled(),
        ) as download:
            with self.assertRaises(DownloadCancelled):
                modrinth.download_mod_file(_version(), self.mods_dir)
        download.assert_called_once()

    def test_reuses_matching_local_copy(self) -> None:
        source_dir = Path(self._temp.name) / "other-instance" / "mods"
        source_dir.mkdir(parents=True)
        (source_dir / FILENAME).write_bytes(PAYLOAD)
        messages: list[str] = []
        with mock.patch.object(modrinth, "download_to_file") as download:
            path = modrinth.download_mod_file(
                _version(),
                self.mods_dir,
                progress_cb=lambda _p, m: messages.append(m),
                search_dirs=[source_dir],
            )
        self.assertEqual(path, self.dest)
        self.assertEqual(self.dest.read_bytes(), PAYLOAD)
        download.assert_not_called()
        self.assertTrue(any("复用" in item for item in messages))

    def test_reuse_rejects_wrong_hash(self) -> None:
        source_dir = Path(self._temp.name) / "other-instance" / "mods"
        source_dir.mkdir(parents=True)
        (source_dir / FILENAME).write_bytes(b"\0" * len(PAYLOAD))

        def fake_download(url, dest, **kwargs):
            Path(dest).write_bytes(PAYLOAD)
            return len(PAYLOAD)

        with mock.patch.object(
            modrinth, "download_to_file", side_effect=fake_download
        ) as download:
            modrinth.download_mod_file(
                _version(), self.mods_dir, search_dirs=[source_dir]
            )
        download.assert_called_once()
        self.assertEqual(self.dest.read_bytes(), PAYLOAD)


if __name__ == "__main__":
    unittest.main()
