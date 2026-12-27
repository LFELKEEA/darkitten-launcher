"""动态分片调度（PCL2 式切分）的离线测试，全部走本地回环 HTTP 服务。"""

from __future__ import annotations

import hashlib
import json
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

from darkitten import content_cache, downloader, net_tune  # noqa: E402


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _RangeHandler(BaseHTTPRequestHandler):
    """记录每个 Range 请求的静态文件服务，可把首个分片放慢。"""

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802
        server = self.server
        payload: bytes = server.payload  # type: ignore[attr-defined]
        range_header = self.headers.get("Range") or ""
        match = re.match(r"bytes=(\d+)-(\d*)", range_header)
        if not match:
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else len(payload) - 1
        end = min(end, len(payload) - 1)
        server.ranges.append((start, end))  # type: ignore[attr-defined]
        body = payload[start : end + 1]
        self.send_response(206)
        self.send_header(
            "Content-Range", f"bytes {start}-{end}/{len(payload)}"
        )
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        slow = False
        with server.lock:  # type: ignore[attr-defined]
            if (
                server.slow_start is not None  # type: ignore[attr-defined]
                and start == server.slow_start  # type: ignore[attr-defined]
                and server.slow_calls > 0  # type: ignore[attr-defined]
            ):
                server.slow_calls -= 1  # type: ignore[attr-defined]
                slow = True
        try:
            if slow:
                # 先挂一会儿再发数据：确保切分发生时这个分片还没有写入
                # 任何字节、剩余量最大，动态切分必然切它。
                time.sleep(server.slow_delay)  # type: ignore[attr-defined]
                # 约 2.5 MB/s：足够让其他分片先完成并触发动态切分，
                # 又不至于把测试拖到秒级以上。
                step = 64 * 1024
                for offset in range(0, len(body), step):
                    self.wfile.write(body[offset : offset + step])
                    self.wfile.flush()
                    time.sleep(0.025)
            else:
                self.wfile.write(body)
        except Exception:
            pass

    def log_message(self, *args) -> None:  # noqa: D102
        pass


class _QuietServer(ThreadingHTTPServer):
    """慢连接被客户端主动断开是测试的预期行为，不打印服务端堆栈。"""

    daemon_threads = True

    def handle_error(self, request, client_address) -> None:  # noqa: D102
        pass


def _serve(payload: bytes) -> ThreadingHTTPServer:
    server = _QuietServer(("127.0.0.1", _free_port()), _RangeHandler)
    server.payload = payload  # type: ignore[attr-defined]
    server.ranges = []  # type: ignore[attr-defined]
    server.lock = threading.Lock()  # type: ignore[attr-defined]
    server.slow_start = None  # type: ignore[attr-defined]
    server.slow_calls = 0  # type: ignore[attr-defined]
    server.slow_delay = 0.0  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _url(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_port}/file.bin"


def _fast_profile() -> None:
    net_tune._profile = net_tune.NetProfile(level="fast", updated=0.0)
    net_tune._profiled_at = time.time()
    net_tune._disk_loaded = True


class DynamicSegmentTests(unittest.TestCase):
    def setUp(self) -> None:
        _fast_profile()
        # 17.5 MB，刚好越过 DYNAMIC_SPLIT_MIN_FILE（16 MB）。
        self.payload = bytes(range(256)) * (70 * 1024)
        self.total = len(self.payload)
        self.sha1 = hashlib.sha1(self.payload).hexdigest()
        self.servers: list[ThreadingHTTPServer] = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for patcher in (
            mock.patch.object(net_tune, "ensure_profile", lambda *a, **k: None),
            mock.patch.object(net_tune, "note_failure", lambda *a, **k: None),
            mock.patch.object(net_tune, "note_success", lambda *a, **k: None),
            # 这些用例断言真实的 HTTP 分段请求，不能被内容缓存短路。
            mock.patch.object(content_cache, "enabled", return_value=False),
        ):
            patcher.start()
            self.addCleanup(mock.patch.stopall)

    def tearDown(self) -> None:
        for server in self.servers:
            server.shutdown()
            server.server_close()

    def _start(self, payload: bytes) -> ThreadingHTTPServer:
        server = _serve(payload)
        self.servers.append(server)
        return server

    def test_large_file_downloads_correctly(self) -> None:
        server = self._start(self.payload)
        dest = Path(self.tmp.name) / "big.bin"
        written = downloader.download_to_file(
            _url(server),
            dest,
            sha1=self.sha1,
            size=self.total,
            connections=4,
            timeout=10,
        )
        self.assertEqual(written, self.total)
        self.assertEqual(dest.read_bytes(), self.payload)
        self.assertGreaterEqual(len(server.ranges), 4)  # type: ignore[attr-defined]

    def test_64_connections_download_correctly(self) -> None:
        server = self._start(self.payload)
        dest = Path(self.tmp.name) / "wide.bin"
        written = downloader.download_to_file(
            _url(server),
            dest,
            sha1=self.sha1,
            size=self.total,
            connections=64,
            timeout=10,
        )
        self.assertEqual(written, self.total)
        self.assertEqual(dest.read_bytes(), self.payload)
        # 17.5MB // 512KB = 35 段，用户选 64 线程时按 35 条连接并发。
        self.assertGreaterEqual(len(server.ranges), 32)  # type: ignore[attr-defined]

    def test_slow_segment_is_split_away(self) -> None:
        server = self._start(self.payload)
        server.slow_start = 0  # type: ignore[attr-defined]
        server.slow_calls = 1  # type: ignore[attr-defined]
        server.slow_delay = 0.3  # type: ignore[attr-defined]
        dest = Path(self.tmp.name) / "split.bin"
        started = time.monotonic()
        written = downloader.download_to_file(
            _url(server),
            dest,
            sha1=self.sha1,
            size=self.total,
            connections=4,
            timeout=10,
        )
        elapsed = time.monotonic() - started
        self.assertEqual(written, self.total)
        self.assertEqual(dest.read_bytes(), self.payload)
        # 慢分片（第 0 段）尾部必须出现一个新的请求区间；初始等分
        # 的 4 个区间终点固定，只切分会产生这种形态。
        per_segment = (self.total + 3) // 4
        tail_pieces = [
            (start, end)
            for start, end in server.ranges  # type: ignore[attr-defined]
            if 0 < start < end == per_segment - 1
        ]
        self.assertTrue(tail_pieces, "慢分片没有被切分")
        self.assertLess(elapsed, 8.0)

    def test_small_file_keeps_static_path(self) -> None:
        # 8 MB：低于动态切分阈值，应保持静态等分，恰好 4 个请求。
        payload = bytes(range(256)) * (32 * 1024)
        server = self._start(payload)
        dest = Path(self.tmp.name) / "small.bin"
        written = downloader.download_to_file(
            _url(server),
            dest,
            sha1=hashlib.sha1(payload).hexdigest(),
            size=len(payload),
            connections=4,
            timeout=10,
        )
        self.assertEqual(written, len(payload))
        self.assertEqual(dest.read_bytes(), payload)
        self.assertEqual(
            sorted(server.ranges),  # type: ignore[attr-defined]
            [
                (0, 2097151),
                (2097152, 4194303),
                (4194304, 6291455),
                (6291456, 8388607),
            ],
        )

    def test_resume_with_split_ranges(self) -> None:
        server = self._start(self.payload)
        dest = Path(self.tmp.name) / "resume.bin"
        part = dest.with_name(dest.name + ".part")
        # 模拟上次下载被取消后留下的切分布局：编号 4 的区间插在 0 与 1
        # 之间，合并必须按起始偏移排序，不能按编号。
        per_segment = (self.total + 3) // 4
        cut = 1835008
        split_start = per_segment - cut
        ranges = [
            (0, 0, split_start - 1),
            (4, split_start, per_segment - 1),
            (1, per_segment, 2 * per_segment - 1),
            (2, 2 * per_segment, 3 * per_segment - 1),
            (3, 3 * per_segment, self.total - 1),
        ]
        for index, start, end in ranges:
            seg = downloader._segment_path(part, index)
            if index in (0, 1):
                # 0、1 只下了一部分，其余区间已完整。
                size = min(1024 * 1024, end - start + 1)
            else:
                size = end - start + 1
            seg.write_bytes(self.payload[start : start + size])
        Path(str(part) + ".json").write_text(
            json.dumps(
                {
                    "url": _url(server),
                    "size": self.total,
                    "sha1": self.sha1,
                    "mode": "segments",
                    "ranges": [list(item) for item in ranges],
                }
            ),
            encoding="utf-8",
        )

        written = downloader.download_to_file(
            _url(server),
            dest,
            sha1=self.sha1,
            size=self.total,
            connections=4,
            timeout=10,
        )
        self.assertEqual(written, self.total)
        self.assertEqual(dest.read_bytes(), self.payload)
        self.assertFalse(part.exists())
        self.assertFalse(Path(str(part) + ".json").exists())
        for index in range(5):
            self.assertFalse(downloader._segment_path(part, index).exists())

    def test_resume_plan_rejects_overflow_index(self) -> None:
        meta = {
            "url": "u",
            "size": 100,
            "sha1": "",
            "mode": "segments",
            "ranges": [[0, 0, 49], [downloader.MAX_SEGMENTS, 50, 99]],
        }
        self.assertIsNone(downloader._resume_plan(meta, "u", 100, ""))
        meta["ranges"] = [[0, 0, 49], [downloader.MAX_SEGMENTS - 1, 50, 99]]
        plan = downloader._resume_plan(meta, "u", 100, "")
        self.assertIsNotNone(plan)
        self.assertEqual(plan.mode, "segments")
        self.assertEqual(len(plan.ranges), 2)

    def test_initial_segment_count_goes_to_64(self) -> None:
        mb = 1024 * 1024
        # 55MB 的文件选 64 线程，应该真的切成 64 段。
        self.assertEqual(downloader._segment_count(55 * mb, 64), 64)
        # 16 线程保持 16 段，交给动态切分处理慢段。
        self.assertEqual(downloader._segment_count(55 * mb, 16), 16)
        # 不超过 MAX_SEGMENTS。
        self.assertEqual(
            downloader._segment_count(200 * mb, 128),
            downloader.MAX_SEGMENTS,
        )
        # 每段至少 512KB：8MB 文件最多 16 段。
        self.assertEqual(downloader._segment_count(8 * mb, 64), 16)
        # 1MB 文件只够切 2 段；单连接不切。
        self.assertEqual(downloader._segment_count(mb, 64), 2)
        self.assertEqual(downloader._segment_count(55 * mb, 1), 1)


if __name__ == "__main__":
    unittest.main()
