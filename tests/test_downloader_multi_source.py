"""多源分段下载与低速早断的单元测试，全部走本地回环 HTTP 服务。"""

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
    download_telemetry,
    downloader,
    net_tune,
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _FileHandler(BaseHTTPRequestHandler):
    """支持 Range 的静态文件服务；模式由 server.mode 控制。"""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802
        payload: bytes = self.server.payload  # type: ignore[attr-defined]
        mode: str = self.server.mode  # type: ignore[attr-defined]
        self.server.hits += 1  # type: ignore[attr-defined]
        if mode == "404":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if mode == "slow":
            # 只挤一点点数据然后挂着，触发下载器的低速早断。
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                for _ in range(40):
                    self.wfile.write(b"\0" * 4)
                    self.wfile.flush()
                    time.sleep(0.2)
            except Exception:
                pass
            return

        range_header = self.headers.get("Range") or ""
        match = re.match(r"bytes=(\d+)-(\d*)", range_header)
        if match and mode == "range-broken":
            # 声明完整的分段长度却立即断开，模拟 CDN 反复重置分段连接。
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else len(payload) - 1
            end = min(end, len(payload) - 1)
            self.send_response(206)
            self.send_header(
                "Content-Range", f"bytes {start}-{end}/{len(payload)}"
            )
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            self.wfile.flush()
            self.close_connection = True
            return
        if match and mode == "range":
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else len(payload) - 1
            end = min(end, len(payload) - 1)
            body = payload[start : end + 1]
            self.send_response(206)
            self.send_header(
                "Content-Range", f"bytes {start}-{end}/{len(payload)}"
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        # mode == "no-range"：始终整文件 200，模拟不支持分段的源。
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:  # noqa: D102
        pass


def _serve(payload: bytes, mode: str) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", _free_port()), _FileHandler)
    server.payload = payload  # type: ignore[attr-defined]
    server.mode = mode  # type: ignore[attr-defined]
    server.hits = 0  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _url(server: ThreadingHTTPServer, name: str = "file.bin") -> str:
    return f"http://127.0.0.1:{server.server_port}/{name}"


def _fast_profile() -> None:
    net_tune._profile = net_tune.NetProfile(level="fast", updated=0.0)
    net_tune._profiled_at = time.time()
    net_tune._disk_loaded = True


class MultiSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        _fast_profile()
        self.payload = bytes(range(256)) * (12 * 1024)  # 3 MB
        self.sha1 = hashlib.sha1(self.payload).hexdigest()
        self.servers: list[ThreadingHTTPServer] = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for patcher in (
            mock.patch.object(net_tune, "ensure_profile", lambda *a, **k: None),
            mock.patch.object(net_tune, "note_failure", lambda *a, **k: None),
            mock.patch.object(net_tune, "note_success", lambda *a, **k: None),
            # 断言真实请求分布，禁用内容缓存避免跨用例命中。
            mock.patch.object(content_cache, "enabled", return_value=False),
        ):
            patcher.start()
            self.addCleanup(mock.patch.stopall)

    def tearDown(self) -> None:
        for server in self.servers:
            server.shutdown()
            server.server_close()

    def _start(self, payload: bytes, mode: str) -> ThreadingHTTPServer:
        server = _serve(payload, mode)
        self.servers.append(server)
        return server

    def test_segments_spread_across_sources(self) -> None:
        primary = self._start(self.payload, "range")
        mirror = self._start(self.payload, "range")
        dest = Path(self.tmp.name) / "out.bin"
        written = downloader.download_to_file(
            _url(primary),
            dest,
            urls=[_url(mirror)],
            sha1=self.sha1,
            size=len(self.payload),
            connections=4,
            timeout=5,
        )
        self.assertEqual(written, len(self.payload))
        self.assertEqual(dest.read_bytes(), self.payload)
        self.assertGreaterEqual(primary.hits, 1)
        # 分段在线路间轮转，镜像应当真实承担了一部分分段。
        self.assertGreaterEqual(mirror.hits, 1)

    def test_dead_source_falls_back(self) -> None:
        primary = self._start(b"", "404")
        mirror = self._start(self.payload, "range")
        dest = Path(self.tmp.name) / "out.bin"
        downloader.download_to_file(
            _url(primary),
            dest,
            urls=[_url(mirror)],
            sha1=self.sha1,
            size=len(self.payload),
            connections=2,
            timeout=5,
        )
        self.assertEqual(dest.read_bytes(), self.payload)

    def test_download_records_telemetry_traffic(self) -> None:
        download_telemetry.reset()
        server = self._start(self.payload, "range")
        dest = Path(self.tmp.name) / "out.bin"
        downloader.download_to_file(
            _url(server),
            dest,
            sha1=self.sha1,
            size=len(self.payload),
            connections=4,
            timeout=5,
        )
        data = download_telemetry.snapshot()
        self.assertEqual(data["download_bytes"], len(self.payload))
        self.assertEqual(data["download_files"], 1)
        self.assertEqual(data["cache_hits"], 0)
        download_telemetry.reset()

    def test_existing_target_records_local_reuse(self) -> None:
        download_telemetry.reset()
        server = self._start(self.payload, "range")
        dest = Path(self.tmp.name) / "out.bin"
        for _ in range(2):
            downloader.download_to_file(
                _url(server),
                dest,
                sha1=self.sha1,
                size=len(self.payload),
                connections=2,
                timeout=5,
            )
        data = download_telemetry.snapshot()
        self.assertEqual(data["download_files"], 1)
        self.assertEqual(data["local_hits"], 1)
        self.assertEqual(data["local_bytes"], len(self.payload))
        self.assertEqual(data["download_bytes"], len(self.payload))
        download_telemetry.reset()

    def test_source_without_range_falls_back(self) -> None:
        primary = self._start(self.payload, "no-range")
        mirror = self._start(self.payload, "range")
        dest = Path(self.tmp.name) / "out.bin"
        downloader.download_to_file(
            _url(primary),
            dest,
            urls=[_url(mirror)],
            sha1=self.sha1,
            size=len(self.payload),
            connections=2,
            timeout=5,
        )
        self.assertEqual(dest.read_bytes(), self.payload)

    def test_slow_connection_is_cut_early(self) -> None:
        slow = self._start(self.payload, "slow")
        fast = self._start(self.payload, "range")
        dest = Path(self.tmp.name) / "seg.bin"
        started = time.monotonic()
        with mock.patch.object(downloader, "SLOW_WINDOW_SECONDS", 0.4), (
            mock.patch.object(downloader, "SLOW_WINDOW_BYTES", 32)
        ):
            downloader._download_segment(
                [_url(slow), _url(fast)],
                dest,
                0,
                len(self.payload) - 1,
                threading.Event(),
                lambda count: None,
                attempts=1,
                timeout=2.0,
            )
        elapsed = time.monotonic() - started
        self.assertEqual(dest.read_bytes(), self.payload)
        # 慢源应该在低速窗口判定后被踢掉，而不是耗到 2 秒超时。
        self.assertLess(elapsed, 4.0)
        self.assertGreaterEqual(fast.hits, 1)

    def test_segmented_failure_falls_back_to_single_stream(self) -> None:
        server = self._start(self.payload, "range-broken")
        dest = Path(self.tmp.name) / "fallback.bin"
        with mock.patch.object(net_tune, "attempts", lambda: 1):
            written = downloader.download_to_file(
                _url(server),
                dest,
                sha1=self.sha1,
                size=len(self.payload),
                connections=4,
                timeout=5,
            )
        self.assertEqual(written, len(self.payload))
        self.assertEqual(dest.read_bytes(), self.payload)
        # 分段全部失败后必须真的退回单流，而不是直接报错。
        self.assertFalse((dest.parent / (dest.name + ".part")).exists())

    def test_large_file_keeps_segments_when_segmented_fails(self) -> None:
        server = self._start(self.payload, "range-broken")
        dest = Path(self.tmp.name) / "large.bin"
        with mock.patch.object(
            downloader, "SEGMENT_FALLBACK_MAX", 1024
        ), mock.patch.object(net_tune, "attempts", lambda: 1):
            with self.assertRaises(downloader.TransferError):
                downloader.download_to_file(
                    _url(server),
                    dest,
                    sha1=self.sha1,
                    size=len(self.payload),
                    connections=4,
                    timeout=5,
                )
        self.assertFalse(dest.exists())
        # 大文件保留分片，下次可以断点续传而不是从头再来。
        self.assertTrue(
            (dest.parent / (dest.name + ".part.seg0")).exists()
        )

    def test_candidates_dedupe_and_strip(self) -> None:
        self.assertEqual(
            downloader._url_candidates(
                [" https://a/1 ", "https://a/1", "", "https://b/2"]
            ),
            ["https://a/1", "https://b/2"],
        )
        self.assertEqual(
            downloader._url_candidates("https://a/1"), ["https://a/1"]
        )


class _FakeSocket:
    def __init__(self) -> None:
        self.shutdown_calls: list[int] = []
        self.closed = False

    def shutdown(self, how: int) -> None:
        self.shutdown_calls.append(how)

    def close(self) -> None:
        self.closed = True


class _FakeFp:
    def __init__(self, sock: _FakeSocket) -> None:
        self._sock = sock


class _ProxyResponse:
    """模拟走系统代理时的 urllib 原生响应：没有 abort()。"""

    def __init__(self, sock: _FakeSocket) -> None:
        self.fp = _FakeFp(sock)
        self.close_called = False

    def close(self) -> None:
        self.close_called = True


class ProxyAbortTests(unittest.TestCase):
    def test_abort_shuts_down_socket_for_proxy_response(self) -> None:
        sock = _FakeSocket()
        response = _ProxyResponse(sock)
        guard = downloader._DownloadGuard(threading.Event(), stall_timeout=60)
        self.addCleanup(guard.stop)
        guarded = downloader._GuardedResponse(response, guard)

        guarded.abort()

        self.assertEqual(sock.shutdown_calls, [socket.SHUT_RDWR])
        self.assertTrue(sock.closed)
        # 先断 socket 才能打断阻塞中的 recv；不能只调 close。
        self.assertFalse(response.close_called)

    def test_response_socket_returns_none_when_not_found(self) -> None:
        self.assertIsNone(downloader._response_socket(object()))
        self.assertIsNone(downloader._response_socket(None))


if __name__ == "__main__":
    unittest.main()
