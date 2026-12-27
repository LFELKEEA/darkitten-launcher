"""整合包导入复用本地文件、批量下载卡死看门狗的离线测试。"""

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

from darkitten import downloader, net_tune, scheduler  # noqa: E402
from darkitten.downloader import (  # noqa: E402
    BatchDownload,
    DownloadCancelled,
    TransferError,
    download_batch,
)
from darkitten.modrinth_pack import (  # noqa: E402
    ModrinthPackError,
    import_modrinth_pack,
)


def _reset_net(level: str = "normal") -> None:
    net_tune._profile = net_tune.NetProfile(level=level, updated=time.time())
    net_tune._profiled_at = time.time()
    net_tune._disk_loaded = True
    net_tune._outcomes.clear()


def _build_pack(
    path: Path, files: list[dict], overrides: dict[str, bytes] | None = None
) -> None:
    manifest = {
        "formatVersion": 1,
        "game": "minecraft",
        "versionId": "1.0.0",
        "name": "PHS 测试包",
        "files": files,
        "dependencies": {"minecraft": "1.21.11", "fabric-loader": "0.16.9"},
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("modrinth.index.json", json.dumps(manifest))
        for name, payload in (overrides or {}).items():
            archive.writestr(f"overrides/{name}", payload)


def _file_entry(path: str, payload: bytes) -> dict:
    return {
        "path": path,
        "hashes": {"sha1": hashlib.sha1(payload).hexdigest()},
        "fileSize": len(payload),
        # 用 Modrinth CDN 地址，测试时不会触发回退查询。
        "downloads": [
            f"https://cdn.modrinth.com/data/test/versions/1/{Path(path).name}"
        ],
    }


class ImportReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset_net()
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.game_dir = self.root / "minecraft"
        self.game_dir.mkdir()
        self.payload = b"mod-bytes-for-reuse-test"
        self.pack = self.root / "pack.mrpack"
        _build_pack(self.pack, [_file_entry("mods/sample.jar", self.payload)])

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _import(self, download_func, pack=None, target="PHS-Test", **kwargs):
        calls: list[str] = []

        def fake_download(url, dest, **kwargs):
            calls.append(url)
            return download_func(url, dest, **kwargs)

        result = import_modrinth_pack(
            pack or self.pack,
            self.game_dir,
            target,
            loader_installer=lambda *args, **cb_kwargs: (
                "fabric-loader-test-1.21.11"
            ),
            download_func=fake_download,
            **kwargs,
        )
        return result, calls

    def test_existing_matching_file_is_reused(self) -> None:
        source = self.game_dir / "mods" / "sample.jar"
        source.parent.mkdir(parents=True)
        source.write_bytes(self.payload)

        result, calls = self._import(
            lambda *args, **kwargs: self.fail("不应联网下载已存在的文件")
        )
        self.assertEqual(result.reused_files, 1)
        self.assertEqual(result.downloaded_files, 0)
        self.assertEqual(calls, [])
        destination = (
            self.game_dir / "versions" / "PHS-Test" / "mods" / "sample.jar"
        )
        self.assertEqual(destination.read_bytes(), self.payload)

    def test_same_name_different_hash_still_downloads(self) -> None:
        source = self.game_dir / "mods" / "sample.jar"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"x" * len(self.payload))

        def download(url, dest, **kwargs):
            Path(dest).write_bytes(self.payload)
            progress = kwargs.get("progress_cb")
            if progress is not None:
                progress(len(self.payload), len(self.payload))
            return len(self.payload)

        result, calls = self._import(download)
        self.assertEqual(result.reused_files, 0)
        self.assertEqual(result.downloaded_files, 1)
        self.assertEqual(len(calls), 1)
        destination = (
            self.game_dir / "versions" / "PHS-Test" / "mods" / "sample.jar"
        )
        self.assertEqual(destination.read_bytes(), self.payload)

    def test_overrides_extracted_before_download_finishes(self) -> None:
        """自带的 config 等文件必须先落盘，下载挂了也不影响本地内容。"""
        pack = self.root / "with-overrides.mrpack"
        _build_pack(
            pack,
            [_file_entry("mods/sample.jar", self.payload)],
            overrides={
                "config/test.toml": b"enabled = true\n",
                "mods/.keep": b"",
            },
        )

        def always_fail(url, dest, **kwargs):
            raise RuntimeError("模拟 400MB 模组下载失败")

        with self.assertRaises(ModrinthPackError):
            self._import(always_fail, pack=pack)

        version_root = self.game_dir / "versions" / "PHS-Test"
        self.assertEqual(
            (version_root / "config" / "test.toml").read_bytes(),
            b"enabled = true\n",
        )
        # 版本骨架已经写入，下次导入可以直接续传。
        wrapper = version_root / "PHS-Test.json"
        self.assertTrue(wrapper.exists())
        data = json.loads(wrapper.read_text(encoding="utf-8"))
        self.assertEqual(data.get("id"), "PHS-Test")
        self.assertTrue(data.get("inheritsFrom"))

    def test_mod_download_overlaps_loader_install(self) -> None:
        """加载器还没装完时，Mod 文件就应该已经开始下载。"""
        download_started = threading.Event()
        loader_blocked = threading.Event()

        def download(url, dest, **kwargs):
            download_started.set()
            Path(dest).write_bytes(self.payload)
            return len(self.payload)

        def loader(*args, **kwargs):
            self.assertTrue(
                download_started.wait(5),
                "加载器安装期间文件下载应已开始",
            )
            # 让加载器多停一会儿，确认下载与安装确实在并行推进。
            loader_blocked.set()
            time.sleep(0.2)
            return "fabric-loader-test-1.21.11"

        result = import_modrinth_pack(
            self.pack,
            self.game_dir,
            "PHS-Overlap",
            loader_installer=loader,
            download_func=download,
        )
        self.assertTrue(loader_blocked.is_set())
        self.assertEqual(result.downloaded_files, 1)
        destination = (
            self.game_dir / "versions" / "PHS-Overlap" / "mods" / "sample.jar"
        )
        self.assertEqual(destination.read_bytes(), self.payload)


class WrapperResumeTests(unittest.TestCase):
    """上次导入中断留下的版本骨架应该可以继续导入。"""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _wrapper(self, version_id: str, data: dict) -> Path:
        folder = self.root / "versions" / version_id
        folder.mkdir(parents=True)
        path = folder / f"{version_id}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_thin_wrapper_is_resumable(self) -> None:
        from darkitten.ui.pack_dialog import _pack_wrapper_resumable

        self._wrapper(
            "Hubumon",
            {
                "id": "Hubumon",
                "inheritsFrom": "neoforge-21.1.257",
                "type": "release",
                "name": "Hubumon",
            },
        )
        self.assertTrue(
            _pack_wrapper_resumable(self.root / "versions" / "Hubumon", "Hubumon")
        )

    def test_complete_version_is_not_resumable(self) -> None:
        from darkitten.ui.pack_dialog import _pack_wrapper_resumable

        self._wrapper(
            "Hubumon",
            {
                "id": "Hubumon",
                "inheritsFrom": "neoforge-21.1.257",
                "libraries": [{"name": "x"}],
                "mainClass": "x.Y",
            },
        )
        self.assertFalse(
            _pack_wrapper_resumable(self.root / "versions" / "Hubumon", "Hubumon")
        )

    def test_missing_wrapper_is_not_resumable(self) -> None:
        from darkitten.ui.pack_dialog import _pack_wrapper_resumable

        self.assertFalse(
            _pack_wrapper_resumable(self.root / "versions" / "Nope", "Nope")
        )


class BatchStallTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset_net()
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def test_stalled_url_switches_to_next(self) -> None:
        calls: list[str] = []

        def fake_download(url, dest, **kwargs):
            calls.append(url)
            event = kwargs.get("cancel_event")
            if "slow" in url:
                if event is not None and event.wait(5):
                    raise DownloadCancelled()
                raise RuntimeError("没有触发卡死看门狗")
            Path(dest).write_bytes(b"ok")
            return 2

        task = BatchDownload(
            dest=self.root / "a.bin",
            urls=[
                "https://slow.example/a.bin",
                "https://fast.example/a.bin",
            ],
            sha1="",
            size=2,
            label="a.bin",
        )
        started = time.monotonic()
        downloaded, failures = download_batch(
            [task],
            max_workers=1,
            stall_idle=0.3,
            download_func=fake_download,
        )
        elapsed = time.monotonic() - started
        self.assertEqual(downloaded, 1)
        self.assertEqual(failures, [])
        self.assertEqual(
            calls,
            ["https://slow.example/a.bin", "https://fast.example/a.bin"],
        )
        self.assertLess(elapsed, 4.0)

    def test_largest_file_submitted_first(self) -> None:
        """整合包批量下载按大小降序提交，避免大文件排在队尾拖慢整体。"""
        started: list[str] = []

        def fake_download(url, dest, **kwargs):
            started.append(Path(dest).name)
            Path(dest).write_bytes(b"ok")
            return 2

        sizes = [1024, 9 * 1024 * 1024, 4096, 3 * 1024 * 1024]
        tasks = [
            BatchDownload(
                dest=self.root / f"{size}.bin",
                urls=[f"https://example/{size}.bin"],
                sha1="",
                size=size,
                label=f"{size}.bin",
            )
            for size in sizes
        ]
        downloaded, failures = download_batch(
            tasks, max_workers=1, download_func=fake_download
        )
        self.assertEqual(downloaded, 4)
        self.assertEqual(failures, [])
        self.assertEqual(
            started,
            ["9437184.bin", "3145728.bin", "4096.bin", "1024.bin"],
        )

    def test_unknown_size_keeps_relative_order_at_tail(self) -> None:
        started: list[str] = []

        def fake_download(url, dest, **kwargs):
            started.append(Path(dest).name)
            Path(dest).write_bytes(b"ok")
            return 2

        tasks = [
            BatchDownload(dest=self.root / "unknown-a.bin", urls=["https://example/u1"], size=0),
            BatchDownload(dest=self.root / "known-big.bin", urls=["https://example/b"], size=8 * 1024 * 1024),
            BatchDownload(dest=self.root / "unknown-c.bin", urls=["https://example/u2"], size=0),
        ]
        downloaded, failures = download_batch(
            tasks, max_workers=1, download_func=fake_download
        )
        self.assertEqual(downloaded, 3)
        self.assertEqual(failures, [])
        self.assertEqual(started, ["known-big.bin", "unknown-a.bin", "unknown-c.bin"])


class BatchRetryTests(unittest.TestCase):
    """首轮少量失败自动再试一轮，失败过多则直接返回。"""

    def setUp(self) -> None:
        _reset_net()
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def test_failed_task_is_retried_once(self) -> None:
        calls: list[str] = []

        def fake_download(url, dest, **kwargs):
            calls.append(url)
            if len(calls) == 1:
                raise RuntimeError("瞬时连接失败")
            Path(dest).write_bytes(b"ok")
            return 2

        task = BatchDownload(
            dest=self.root / "a.bin",
            urls=["https://example/a.bin"],
            size=2,
            label="a.bin",
        )
        downloaded, failures = download_batch(
            [task],
            max_workers=1,
            download_func=fake_download,
            retry_delay=0,
        )
        self.assertEqual(downloaded, 1)
        self.assertEqual(failures, [])
        self.assertEqual(len(calls), 2)

    def test_too_many_failures_skip_retry(self) -> None:
        calls: list[str] = []

        def always_fail(url, dest, **kwargs):
            calls.append(url)
            raise RuntimeError("连接失败")

        tasks = [
            BatchDownload(
                dest=self.root / f"{index}.bin",
                urls=[f"https://example/{index}.bin"],
                size=2,
                label=f"{index}.bin",
            )
            for index in range(5)
        ]
        downloaded, failures = download_batch(
            tasks,
            max_workers=5,
            download_func=always_fail,
            retry_delay=0,
        )
        self.assertEqual(downloaded, 0)
        self.assertEqual(len(failures), 5)
        # 失败数超过上限，不应再消耗一整轮重试。
        self.assertEqual(len(calls), 5)

    def test_parallel_urls_hands_mirrors_to_downloader(self) -> None:
        calls: list[dict] = []

        def fake_download(url, dest, **kwargs):
            calls.append({"url": url, **kwargs})
            Path(dest).write_bytes(b"ok")
            return 2

        task = BatchDownload(
            dest=self.root / "a.bin",
            urls=[
                "https://official.example/a.bin",
                "https://mirror.example/a.bin",
            ],
            size=2,
            label="a.bin",
            parallel_urls=True,
        )
        with mock.patch.object(
            downloader, "download_to_file", side_effect=fake_download
        ):
            downloaded, failures = download_batch(
                [task], max_workers=1, retry_delay=0
            )
        self.assertEqual(downloaded, 1)
        self.assertEqual(failures, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["url"], "https://official.example/a.bin")
        # 镜像作为 urls 交给下载器内部分段轮转，主 URL 保持断点身份。
        self.assertEqual(
            calls[0]["urls"], ["https://mirror.example/a.bin"]
        )
        self.assertFalse(calls[0]["record_failure"])

    def test_last_candidate_uses_patient_mode(self) -> None:
        """单线路/最后一条候选没有备选可换，滴流也要让它跑完。"""
        calls: list[tuple[str, object]] = []

        def fake_download(url, dest, **kwargs):
            calls.append((url, kwargs.get("patient")))
            if "first" in url:
                raise RuntimeError("模拟线路失败")
            Path(dest).write_bytes(b"ok")
            return 2

        task = BatchDownload(
            dest=self.root / "a.bin",
            urls=[
                "https://first.example/a.bin",
                "https://second.example/a.bin",
            ],
            size=2,
            label="a.bin",
        )
        with mock.patch.object(
            downloader, "download_to_file", side_effect=fake_download
        ):
            downloaded, failures = download_batch(
                [task], max_workers=1, retry_delay=0
            )
        self.assertEqual(downloaded, 1)
        self.assertEqual(failures, [])
        self.assertEqual(
            calls,
            [
                ("https://first.example/a.bin", False),
                ("https://second.example/a.bin", True),
            ],
        )


class RecordFailureFlagTests(unittest.TestCase):
    """批量下载失败不应把整体网络档位降级。"""

    def setUp(self) -> None:
        _reset_net()
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _failure_calls(self, record_failure: bool):
        dest = self.root / f"flag-{record_failure}.bin"
        with mock.patch.object(
            downloader,
            "_download_single",
            side_effect=TransferError("模拟失败"),
        ), mock.patch.object(
            downloader.net_tune, "note_failure"
        ) as note:
            with self.assertRaises(TransferError):
                downloader._download_to_file_impl(
                    "https://example.invalid/a.bin",
                    dest,
                    connections=1,
                    record_failure=record_failure,
                )
        return note

    def test_default_records_failure(self) -> None:
        self._failure_calls(True).assert_called_once()

    def test_disabled_skips_profile_degrade(self) -> None:
        self._failure_calls(False).assert_not_called()


class BatchConnectionBudgetTests(unittest.TestCase):
    """批量下载按文件大小分连接，并用信号量限制整批连接总数。"""

    def setUp(self) -> None:
        _reset_net()
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _task(self, name: str, size: int) -> BatchDownload:
        return BatchDownload(
            dest=self.root / name,
            urls=[f"https://example/{name}"],
            sha1="",
            size=size,
            label=name,
        )

    def test_connections_follow_file_size(self) -> None:
        seen: dict[str, int] = {}

        def fake_download(url, dest, **kwargs):
            seen[Path(dest).name] = kwargs["connections"]
            Path(dest).write_bytes(b"ok")
            return 2

        tasks = [
            self._task("small.bin", 512 * 1024),
            self._task("medium.bin", 2 * 1024 * 1024),
            self._task("large.bin", 16 * 1024 * 1024),
            self._task("huge.bin", 40 * 1024 * 1024),
        ]
        downloaded, failures = download_batch(
            tasks,
            connections=12,
            max_workers=1,
            connection_budget=0,
            download_func=fake_download,
        )
        self.assertEqual(downloaded, 4)
        self.assertEqual(failures, [])
        self.assertEqual(seen["small.bin"], 1)
        self.assertEqual(seen["medium.bin"], 2)
        self.assertEqual(seen["large.bin"], 8)
        self.assertEqual(seen["huge.bin"], 12)

    def test_shared_budget_limits_concurrent_connections(self) -> None:
        active = 0
        peak = 0
        limiter_ids: set[int] = set()
        lock = threading.Lock()

        def fake_download(url, dest, **kwargs):
            nonlocal active, peak
            limiter = kwargs.get("connection_limiter")
            self.assertIsNotNone(limiter)
            with lock:
                limiter_ids.add(id(limiter))
            limiter.acquire()
            try:
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.03)
                Path(dest).write_bytes(b"ok")
            finally:
                with lock:
                    active -= 1
                limiter.release()
            return 2

        tasks = [
            self._task(f"big-{index}.bin", 40 * 1024 * 1024)
            for index in range(6)
        ]
        with mock.patch.object(
            downloader, "download_to_file", side_effect=fake_download
        ):
            downloaded, failures = download_batch(
                tasks,
                connections=6,
                max_workers=6,
                connection_budget=2,
            )
        self.assertEqual(downloaded, 6)
        self.assertEqual(failures, [])
        self.assertEqual(len(limiter_ids), 1)
        self.assertLessEqual(peak, 2)

    def test_default_budget_uses_global_limiter(self) -> None:
        captured: list[object] = []

        def fake_download(url, dest, **kwargs):
            limiter = kwargs["connection_limiter"]
            captured.append(limiter)
            Path(dest).write_bytes(b"ok")
            return 2

        task = self._task("one.bin", 40 * 1024 * 1024)
        with mock.patch.object(
            downloader, "download_to_file", side_effect=fake_download
        ):
            downloaded, _ = download_batch(
                [task], connections=4, max_workers=1
            )
        self.assertEqual(downloaded, 1)
        # 未显式给预算时使用启动器全局信号量，与安装器/Mod 下载共享，
        # 不再按单个批次另造一份预算。
        self.assertEqual(len(captured), 1)
        self.assertIs(captured[0], scheduler.limiter())
        self.assertEqual(
            captured[0]._value, scheduler.connection_budget()  # type: ignore[attr-defined]
        )

    def test_batch_stall_is_capped(self) -> None:
        with mock.patch.object(net_tune, "stall_timeout", return_value=12.0):
            self.assertEqual(downloader.batch_stall_idle(), 20.0)
        with mock.patch.object(net_tune, "stall_timeout", return_value=20.0):
            self.assertEqual(downloader.batch_stall_idle(), 25.0)
        # 弱网档位 stall 是 60 秒，批量里不能照搬。
        with mock.patch.object(net_tune, "stall_timeout", return_value=60.0):
            self.assertEqual(downloader.batch_stall_idle(), 25.0)


class BatchOutcomeAccountingTests(unittest.TestCase):
    """档位窗口按文件计数：多候选失败只记一次，成功也计入。"""

    def setUp(self) -> None:
        _reset_net()
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def test_multi_candidate_failure_counts_once(self) -> None:
        def always_fail(url, dest, **kwargs):
            raise TransferError("模拟失败")

        tasks = [
            BatchDownload(
                dest=self.root / f"fail-{index}.bin",
                urls=[
                    f"https://a.example/{index}",
                    f"https://b.example/{index}",
                ],
                sha1="",
                size=2,
                label=f"fail-{index}.bin",
            )
            for index in range(5)
        ]
        with mock.patch.object(net_tune, "note_failure") as failure:
            downloaded, failures = download_batch(
                tasks,
                max_workers=2,
                max_retry_tasks=0,
                download_func=always_fail,
            )
        self.assertEqual(downloaded, 0)
        self.assertEqual(len(failures), 5)
        self.assertEqual(failure.call_count, 5)

    def test_success_counts_per_file(self) -> None:
        def ok(url, dest, **kwargs):
            Path(dest).write_bytes(b"ok")
            return 2

        tasks = [
            BatchDownload(
                dest=self.root / f"ok-{index}.bin",
                urls=[f"https://example/{index}"],
                sha1="",
                size=2,
                label=f"ok-{index}.bin",
            )
            for index in range(4)
        ]
        with mock.patch.object(net_tune, "note_success") as success:
            downloaded, failures = download_batch(
                tasks, max_workers=2, download_func=ok
            )
        self.assertEqual(downloaded, 4)
        self.assertEqual(failures, [])
        self.assertEqual(success.call_count, 4)


if __name__ == "__main__":
    unittest.main()
