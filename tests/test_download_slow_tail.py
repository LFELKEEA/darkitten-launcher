"""低速滴流早断与批量收尾提示的回归测试，全部走本地回环服务。"""

from __future__ import annotations

import hashlib
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import (  # noqa: E402
    content_cache,
    downloader,
    modrinth,
    net_tune,
    scheduler,
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _RangeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802
        payload: bytes = self.server.payload  # type: ignore[attr-defined]
        self.server.hits += 1  # type: ignore[attr-defined]
        match = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        if match:
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else len(payload) - 1
            end = min(end, len(payload) - 1)
            body = payload[start : end + 1]
            self.send_response(206)
            self.send_header(
                "Content-Range", f"bytes {start}-{end}/{len(payload)}"
            )
        else:
            body = payload
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.server.mode == "trickle":  # type: ignore[attr-defined]
            # 16 KB/s：远低于小文件 24 KB/s 的滴流门槛，但每 0.25 秒
            # 都有数据，不会触发“完全无数据”的 stall 看门狗。
            try:
                for offset in range(0, len(body), 4096):
                    self.wfile.write(body[offset : offset + 4096])
                    self.wfile.flush()
                    time.sleep(0.25)
            except Exception:
                pass
            return
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def log_message(self, *args) -> None:  # noqa: D102
        pass


class _QuietServer(ThreadingHTTPServer):
    """客户端主动断开时不要往测试输出里刷 WinError 10053 堆栈。"""

    def handle_error(self, request, client_address) -> None:  # noqa: D102
        pass


def _serve(payload: bytes, mode: str) -> ThreadingHTTPServer:
    server = _QuietServer(("127.0.0.1", _free_port()), _RangeHandler)
    server.payload = payload  # type: ignore[attr-defined]
    server.mode = mode  # type: ignore[attr-defined]
    server.hits = 0  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _url(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_port}/file.bin"


class SlowDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.payload = bytes(range(256)) * (12 * 1024)  # 3 MB
        self.sha1 = hashlib.sha1(self.payload).hexdigest()
        self.servers: list[ThreadingHTTPServer] = []
        patchers = (
            mock.patch.object(net_tune, "ensure_profile", lambda *a, **k: None),
            mock.patch.object(net_tune, "note_success", lambda *a, **k: None),
            mock.patch.object(net_tune, "note_failure", lambda *a, **k: None),
            mock.patch.object(net_tune, "connections", lambda value: value),
            mock.patch.object(content_cache, "enabled", return_value=False),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        for server in self.servers:
            server.shutdown()
            server.server_close()

    def _start(self, mode: str) -> ThreadingHTTPServer:
        server = _serve(self.payload, mode)
        self.servers.append(server)
        return server

    def test_slow_rate_scales_with_connections(self) -> None:
        self.assertEqual(
            downloader._slow_rate_for(1), float(downloader.SLOW_RATE_TOTAL)
        )
        self.assertEqual(
            downloader._slow_rate_for(4), downloader.SLOW_RATE_TOTAL / 4
        )
        self.assertEqual(
            downloader._slow_rate_for(64), float(downloader.SLOW_RATE_FLOOR)
        )

    def test_connection_too_slow_uses_remaining_time(self) -> None:
        # 小文件只看绝对下限。
        self.assertTrue(
            downloader._connection_too_slow(
                20 * 1024, 500 * 1024, downloader.SLOW_RATE_TOTAL
            )
        )
        self.assertFalse(
            downloader._connection_too_slow(
                40 * 1024, 500 * 1024, downloader.SLOW_RATE_TOTAL
            )
        )
        # 大文件按“剩余时间”判断：100 KB/s 下还要 1000 秒，值得换线；
        # 3 MB 时只剩 30 秒，不折腾。
        self.assertTrue(
            downloader._connection_too_slow(
                100 * 1024, 100 * 1024 * 1024, 384 * 1024
            )
        )
        self.assertFalse(
            downloader._connection_too_slow(
                100 * 1024, 3 * 1024 * 1024, 384 * 1024
            )
        )

    def test_trickle_segment_switches_to_fast_mirror(self) -> None:
        slow = self._start("trickle")
        fast = self._start("fast")
        dest = Path(self.tmp.name) / "out.bin"
        started = time.monotonic()
        with mock.patch.object(downloader, "SLOW_WINDOW_SECONDS", 0.4):
            downloader.download_to_file(
                _url(slow),
                dest,
                urls=[_url(fast)],
                sha1=self.sha1,
                size=len(self.payload),
                connections=2,
                timeout=5,
            )
        elapsed = time.monotonic() - started
        self.assertEqual(dest.read_bytes(), self.payload)
        self.assertGreaterEqual(fast.hits, 1)
        # 不换线的话，3 MB 的慢分段要跑三分钟；这里必须在几秒内完成。
        self.assertLess(elapsed, 8.0)

    def test_switch_on_slow_aborts_single_route_quickly(self) -> None:
        slow = self._start("trickle")
        dest = Path(self.tmp.name) / "switch.bin"
        started = time.monotonic()
        with mock.patch.object(downloader, "SLOW_WINDOW_SECONDS", 0.4):
            with self.assertRaises(downloader.RouteTooSlow):
                downloader.download_to_file(
                    _url(slow),
                    dest,
                    sha1=self.sha1,
                    size=len(self.payload),
                    connections=1,
                    timeout=5,
                    switch_on_slow=True,
                )
        elapsed = time.monotonic() - started
        # 两个窗口就该放弃；不能把 8 次早断预算耗在同一条线路上。
        self.assertLess(elapsed, 5.0)
        self.assertLessEqual(slow.hits, 3)

    def test_patient_route_finishes_slow_download(self) -> None:
        # 最后一条线路没有备选：速度低于门槛但一直有数据，应当下完，
        # 而不是被低速早断判失败。
        payload = bytes(range(256)) * 160  # 40 KB
        server = _serve(payload, "trickle")
        self.servers.append(server)
        dest = Path(self.tmp.name) / "patient.bin"
        with mock.patch.object(downloader, "SLOW_WINDOW_SECONDS", 0.4):
            downloader.download_to_file(
                _url(server),
                dest,
                sha1=hashlib.sha1(payload).hexdigest(),
                size=len(payload),
                connections=1,
                timeout=5,
                patient=True,
            )
        self.assertEqual(dest.read_bytes(), payload)


class ModFileRouteSwitchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        modrinth.reset_route_state()
        self.payload = bytes(range(256)) * (12 * 1024)  # 3 MB
        self.sha1 = hashlib.sha1(self.payload).hexdigest()
        self.servers: list[ThreadingHTTPServer] = []
        patchers = (
            mock.patch.object(net_tune, "ensure_profile", lambda *a, **k: None),
            mock.patch.object(net_tune, "note_success", lambda *a, **k: None),
            mock.patch.object(net_tune, "note_failure", lambda *a, **k: None),
            mock.patch.object(net_tune, "connections", lambda value: value),
            mock.patch.object(content_cache, "enabled", return_value=False),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        for server in self.servers:
            server.shutdown()
            server.server_close()

    def _start(self, mode: str) -> ThreadingHTTPServer:
        server = _serve(self.payload, mode)
        self.servers.append(server)
        return server

    def test_last_candidate_is_patient(self) -> None:
        modrinth.reset_route_state()
        version = {
            "id": "smoke",
            "files": [
                {
                    "url": "https://a.example/smoke-mod.jar",
                    "filename": "smoke-mod.jar",
                    "size": len(self.payload),
                    "hashes": {"sha1": self.sha1},
                    "primary": True,
                }
            ],
        }
        calls: list[tuple[bool, bool]] = []

        def fake(_url, _dest, **kwargs):
            calls.append(
                (
                    bool(kwargs.get("switch_on_slow")),
                    bool(kwargs.get("patient")),
                )
            )
            raise downloader.RouteTooSlow("连接速度过低，正在切换线路")

        with mock.patch.object(
            modrinth,
            "download_candidates",
            return_value=[
                "https://a.example/smoke-mod.jar",
                "https://b.example/smoke-mod.jar",
            ],
        ), mock.patch.object(modrinth, "download_to_file", side_effect=fake):
            with self.assertRaises(modrinth.ModrinthError):
                modrinth.download_mod_file(
                    version, Path(self.tmp.name) / "mods"
                )
        # 前一条确认滴流后换线，最后一条没有备选，改为耐心跑完。
        self.assertEqual(calls, [(True, False), (False, True)])

    def test_mod_switches_to_fast_mirror_after_two_windows(self) -> None:
        slow = self._start("trickle")
        fast = self._start("fast")
        version = {
            "id": "smoke",
            "files": [
                {
                    "url": _url(slow),
                    "filename": "smoke-mod.jar",
                    "size": len(self.payload),
                    "hashes": {"sha1": self.sha1},
                    "primary": True,
                }
            ],
        }
        started = time.monotonic()
        with mock.patch.object(
            modrinth,
            "download_candidates",
            return_value=[_url(slow), _url(fast)],
        ), mock.patch.object(downloader, "SLOW_WINDOW_SECONDS", 0.4):
            path = modrinth.download_mod_file(
                version, Path(self.tmp.name) / "mods"
            )
        elapsed = time.monotonic() - started
        self.assertEqual(path.read_bytes(), self.payload)
        self.assertGreaterEqual(fast.hits, 1)
        # 之前要等 8 个窗口才换线（约 40 秒）；现在两个窗口就切。
        self.assertLess(elapsed, 8.0)


class BatchTailTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patchers = (
            mock.patch.object(net_tune, "ensure_profile", lambda *a, **k: None),
            mock.patch.object(net_tune, "connections", lambda value: value),
            mock.patch.object(net_tune, "workers", lambda value: value),
            mock.patch.object(net_tune, "note_success", lambda *a, **k: None),
            mock.patch.object(net_tune, "note_failure", lambda *a, **k: None),
        )
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fake_download(self, messages: list[str], delay: float):
        def fake(url, dest, *, progress_cb=None, **_kwargs):
            for step in range(1, 11):
                time.sleep(delay / 10)
                if progress_cb is not None:
                    progress_cb(step * 1000, 10000)
            return 10000

        return fake

    def test_tail_progress_shows_remaining_and_rate(self) -> None:
        messages: list[str] = []
        tasks = [
            downloader.BatchDownload(
                dest=Path(self.tmp.name) / f"tail-{index}.bin",
                urls=["http://example.invalid/file"],
                size=10000,
            )
            for index in range(2)
        ]
        downloaded, failures = downloader.download_batch(
            tasks,
            max_workers=2,
            progress_cb=lambda _percent, message: messages.append(message),
            download_func=self._fake_download(messages, 0.7),
            retry_delay=0,
        )
        self.assertEqual(downloaded, 2)
        self.assertEqual(failures, [])
        self.assertTrue(
            any("剩余 1 个文件" in message for message in messages),
            messages,
        )
        self.assertTrue(
            any(
                "剩余 1 个文件" in message and "当前" in message
                for message in messages
            ),
            messages,
        )

    def test_tail_file_gets_more_connections(self) -> None:
        seen: list[int] = []

        def fake(_url, _dest, *, connections=1, **_kwargs):
            seen.append(connections)
            time.sleep(0.15)
            return 0

        tasks = [
            downloader.BatchDownload(
                dest=Path(self.tmp.name) / f"big-{index}.bin",
                urls=["http://example.invalid/file"],
                size=20 * 1024 * 1024,
            )
            for index in range(2)
        ]
        downloaded, failures = downloader.download_batch(
            tasks,
            connections=4,
            max_workers=2,
            download_func=fake,
            retry_delay=0,
        )
        self.assertEqual(downloaded, 2)
        self.assertEqual(failures, [])
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(count == 8 for count in seen), seen)

    def test_download_error_is_reported_not_swallowed(self) -> None:
        """批量层不能把异常当成功：失败文件必须计入失败并触发重试。"""
        calls: list[int] = []

        def failing(*_args, **_kwargs):
            calls.append(1)
            raise RuntimeError("线路炸了")

        tasks = [
            downloader.BatchDownload(
                dest=Path(self.tmp.name) / "broken.bin",
                urls=["http://example.invalid/file"],
                size=1024,
            )
        ]
        downloaded, failures = downloader.download_batch(
            tasks,
            max_workers=1,
            download_func=failing,
            retry_delay=0,
        )
        self.assertEqual(downloaded, 0)
        self.assertEqual(len(failures), 1)
        self.assertIn("线路炸了", failures[0])
        # 首轮失败 + 少量失败自动重试一轮。
        self.assertEqual(len(calls), 2)

    def test_watchdog_cancel_becomes_route_failure(self) -> None:
        def failing(*_args, **_kwargs):
            raise downloader.DownloadCancelled()

        tasks = [
            downloader.BatchDownload(
                dest=Path(self.tmp.name) / "stalled.bin",
                urls=["http://example.invalid/file"],
                size=1024,
            )
        ]
        downloaded, failures = downloader.download_batch(
            tasks,
            max_workers=1,
            download_func=failing,
            retry_delay=0,
        )
        self.assertEqual(downloaded, 0)
        self.assertEqual(len(failures), 1)
        self.assertIn("没有新数据", failures[0])

    def test_batch_cancel_propagates_to_caller(self) -> None:
        cancel = threading.Event()

        def cancelling(*_args, **_kwargs):
            cancel.set()
            raise downloader.DownloadCancelled()

        tasks = [
            downloader.BatchDownload(
                dest=Path(self.tmp.name) / "cancelled.bin",
                urls=["http://example.invalid/file"],
                size=1024,
            )
        ]
        with self.assertRaises(downloader.DownloadCancelled):
            downloader.download_batch(
                tasks,
                max_workers=1,
                download_func=cancelling,
                cancel_event=cancel,
                retry_delay=0,
            )

    def test_batch_occupies_global_task_budget(self) -> None:
        scheduler.reset_for_tests()
        scheduler.configure(scheduler.MODE_CUSTOM, 2)
        self.addCleanup(scheduler.reset_for_tests)
        self.addCleanup(scheduler.configure, scheduler.MODE_AUTO, 0)
        seen: list[int] = []
        started = threading.Barrier(2, timeout=5)

        def fake(*_args, **_kwargs):
            seen.append(int(scheduler.stats()["tasks_active"]))
            try:
                started.wait(1.0)
            except threading.BrokenBarrierError:
                pass
            time.sleep(0.1)
            return 0

        tasks = [
            downloader.BatchDownload(
                dest=Path(self.tmp.name) / f"slot-{index}.bin",
                urls=["http://example.invalid/file"],
                size=1024,
            )
            for index in range(2)
        ]
        downloaded, failures = downloader.download_batch(
            tasks,
            max_workers=2,
            download_func=fake,
            retry_delay=0,
        )
        self.assertEqual(downloaded, 2)
        self.assertEqual(failures, [])
        self.assertEqual(len(seen), 2)
        # 两个文件都在同一个全局任务预算里，占用应能被统计到。
        self.assertTrue(all(count >= 1 for count in seen), seen)
        self.assertLessEqual(max(seen), 2)
        self.assertEqual(scheduler.task_limiter().active(), 0)


if __name__ == "__main__":
    unittest.main()
