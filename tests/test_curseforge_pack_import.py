"""CurseForge 整合包导入：元数据流式解析、下载与加载器安装并行。"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import content_cache, net_tune  # noqa: E402
from darkitten.curseforge_pack import (  # noqa: E402
    CurseForgePackError,
    import_curseforge_pack,
)


def _reset_net() -> None:
    net_tune._profile = net_tune.NetProfile(level="normal", updated=time.time())
    net_tune._profiled_at = time.time()
    net_tune._disk_loaded = True
    net_tune._outcomes.clear()


def _build_pack(path: Path, projects: list[int]) -> None:
    manifest = {
        "manifestType": "minecraftModpack",
        "manifestVersion": 1,
        "name": "CF 测试包",
        "version": "1.0.0",
        "author": "test",
        "minecraft": {
            "version": "1.20.1",
            "modLoaders": [{"id": "fabric-0.15.0", "primary": True}],
        },
        "files": [
            {"projectID": project, "fileID": project * 10, "required": True}
            for project in projects
        ],
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))


def _metadata(project: int, payload: bytes) -> dict:
    return {
        "files": [
            {
                "primary": True,
                "url": (
                    "https://mediafilez.forgecdn.net/files/"
                    f"{project}/1/mod-{project}.jar"
                ),
                "filename": f"mod-{project}.jar",
                "size": len(payload),
                "hashes": {"sha1": hashlib.sha1(payload).hexdigest()},
            }
        ]
    }


def _project_from_url(url: str) -> int:
    return int(url.split("/files/")[1].split("/")[0])


class CurseForgePackImportTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset_net()
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.game_dir = self.root / "minecraft"
        self.game_dir.mkdir()
        self.pack = self.root / "pack.zip"
        self.payloads = {
            1: b"first-mod-bytes",
            2: b"second-mod-bytes",
            3: b"third-mod-bytes",
        }

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _import(self, fetcher, download, **kwargs):
        loader = kwargs.pop(
            "loader_installer",
            lambda *args, **call_kwargs: "fabric-loader-0.15.0",
        )
        with mock.patch.object(content_cache, "enabled", return_value=False):
            return import_curseforge_pack(
                self.pack,
                self.game_dir,
                "CF-Test",
                loader_installer=loader,
                file_fetcher=fetcher,
                download_func=download,
                **kwargs,
            )

    def test_download_overlaps_loader_install(self) -> None:
        _build_pack(self.pack, [1])
        payload = self.payloads[1]
        download_started = threading.Event()

        def fetcher(project, file_id, **kwargs):
            return _metadata(int(project), payload)

        def download(url, dest, **kwargs):
            download_started.set()
            Path(dest).write_bytes(payload)
            return len(payload)

        def loader(*args, **kwargs):
            self.assertTrue(
                download_started.wait(5),
                "加载器安装期间文件下载应已开始",
            )
            return "fabric-loader-0.15.0"

        result = self._import(fetcher, download, loader_installer=loader)
        self.assertEqual(result.downloaded_files, 1)
        target = (
            self.game_dir / "versions" / "CF-Test" / "mods" / "mod-1.jar"
        )
        self.assertEqual(target.read_bytes(), payload)

    def test_download_starts_before_all_metadata_resolves(self) -> None:
        _build_pack(self.pack, [1, 2, 3])
        download_started = threading.Event()
        others_resolved = threading.Event()
        early_downloads: list[str] = []

        def fetcher(project, file_id, **kwargs):
            number = int(project)
            if number != 1:
                # 后两个文件的元数据故意慢一点：如果实现要等所有元数据
                # 解析完才下载，这里会一直等到超时，测试随即失败。
                download_started.wait(5)
                others_resolved.set()
            return _metadata(number, self.payloads[number])

        def download(url, dest, **kwargs):
            project = _project_from_url(url)
            if not others_resolved.is_set():
                early_downloads.append(str(dest))
            download_started.set()
            Path(dest).write_bytes(self.payloads[project])
            return len(self.payloads[project])

        result = self._import(fetcher, download)
        self.assertTrue(download_started.is_set())
        self.assertTrue(others_resolved.is_set())
        self.assertTrue(early_downloads, "第一个文件应在其余元数据解析完成前开始下载")
        self.assertEqual(result.downloaded_files, 3)
        for project, payload in self.payloads.items():
            target = (
                self.game_dir
                / "versions"
                / "CF-Test"
                / "mods"
                / f"mod-{project}.jar"
            )
            self.assertEqual(target.read_bytes(), payload)

    def test_same_size_different_hash_is_redownloaded(self) -> None:
        _build_pack(self.pack, [1])
        payload = self.payloads[1]
        target = (
            self.game_dir / "versions" / "CF-Test" / "mods" / "mod-1.jar"
        )
        target.parent.mkdir(parents=True)
        target.write_bytes(b"x" * len(payload))
        calls: list[str] = []

        def fetcher(project, file_id, **kwargs):
            return _metadata(int(project), payload)

        def download(url, dest, **kwargs):
            calls.append(url)
            Path(dest).write_bytes(payload)
            return len(payload)

        result = self._import(fetcher, download, resume=True)
        self.assertEqual(result.downloaded_files, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(target.read_bytes(), payload)

    def test_cancel_stops_starting_new_metadata_tasks(self) -> None:
        _build_pack(self.pack, list(range(1, 31)))
        cancel = threading.Event()
        started: list[int] = []
        lock = threading.Lock()

        def fetcher(project, file_id, **kwargs):
            number = int(project)
            with lock:
                started.append(number)
            # 第一批元数据返回前就取消：在途请求会结束，
            # 但不应该继续把剩下的二十多个任务提交出去。
            cancel.set()
            time.sleep(0.05)
            return _metadata(number, b"x")

        def download(url, dest, **kwargs):
            self.fail("取消后不应再开始下载")

        with self.assertRaises(CurseForgePackError):
            self._import(fetcher, download, cancel_event=cancel)

        count = len(started)
        self.assertLessEqual(count, 8)
        time.sleep(0.2)
        self.assertEqual(len(started), count)

    def test_existing_same_hash_is_skipped(self) -> None:
        _build_pack(self.pack, [1])
        payload = self.payloads[1]
        target = (
            self.game_dir / "versions" / "CF-Test" / "mods" / "mod-1.jar"
        )
        target.parent.mkdir(parents=True)
        target.write_bytes(payload)

        def fetcher(project, file_id, **kwargs):
            return _metadata(int(project), payload)

        def download(url, dest, **kwargs):
            self.fail("已存在同哈希文件时不应联网下载")

        result = self._import(fetcher, download, resume=True)
        self.assertEqual(result.downloaded_files, 0)
        self.assertEqual(result.skipped_files, 1)
        self.assertEqual(target.read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
