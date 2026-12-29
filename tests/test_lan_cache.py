from __future__ import annotations

import hashlib
import json
import socket
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import content_cache, lan_cache  # noqa: E402

PAYLOAD = (b"darkitten-lan-cache-" * 20000)[: 300 * 1024]


def _free_port() -> int:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


class _BadHandler(BaseHTTPRequestHandler):
    """故意返回与请求哈希不匹配的内容，用来验证客户端校验。"""

    def log_message(self, _format, *_args):
        return

    def do_GET(self):  # noqa: N802
        body = b"x" * 4096
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class LanCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.base = Path(self._temp.name)
        self._old_cache_root = content_cache.root()
        self._old_cache_enabled = content_cache.enabled()
        content_cache.configure(
            enabled=True, root=self.base / "cache", limit_mb=0
        )
        lan_cache.stop()
        lan_cache.configure(enabled=False, port=lan_cache.DEFAULT_PORT, peers="")
        self.port = _free_port()

    def tearDown(self) -> None:
        lan_cache.stop()
        lan_cache.configure(enabled=False, port=lan_cache.DEFAULT_PORT, peers="")
        content_cache.configure(
            root=self._old_cache_root, enabled=self._old_cache_enabled
        )
        self._temp.cleanup()

    def _seed_cache(self) -> str:
        digest = _sha1(PAYLOAD)
        source = self.base / "seed.bin"
        source.write_bytes(PAYLOAD)
        self.assertIsNotNone(
            content_cache.ingest(source, digest, size=len(PAYLOAD), verify=True)
        )
        return digest

    def test_disabled_is_noop(self) -> None:
        digest = _sha1(PAYLOAD)
        dest = self.base / "out" / "payload.bin"
        self.assertFalse(lan_cache.fetch(digest, dest, len(PAYLOAD)))
        self.assertFalse(dest.exists())
        self.assertFalse(lan_cache.start())

    def test_roundtrip_and_health(self) -> None:
        digest = self._seed_cache()
        lan_cache.configure(
            enabled=True,
            port=self.port,
            peers=[f"http://127.0.0.1:{self.port}"],
        )
        self.assertTrue(lan_cache.start())

        with urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}/health", timeout=5
        ) as response:
            self.assertEqual(response.status, 200)
            payload = json.loads(response.read().decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["files"], 1)

        dest = self.base / "target" / "payload.bin"
        self.assertTrue(lan_cache.fetch(digest, dest, len(PAYLOAD)))
        self.assertEqual(dest.read_bytes(), PAYLOAD)
        self.assertIsNotNone(content_cache.lookup(digest, len(PAYLOAD)))

        missing = self.base / "target" / "missing.bin"
        self.assertFalse(lan_cache.fetch("0" * 40, missing, 0))
        self.assertFalse(missing.exists())

    def test_range_request(self) -> None:
        digest = self._seed_cache()
        lan_cache.configure(
            enabled=True,
            port=self.port,
            peers=[f"http://127.0.0.1:{self.port}"],
        )
        self.assertTrue(lan_cache.start())
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/sha1/{digest}",
            headers={"Range": "bytes=10-109"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(
                response.headers.get("Content-Range"),
                f"bytes 10-109/{len(PAYLOAD)}",
            )
            self.assertEqual(response.read(), PAYLOAD[10:110])

    def test_bad_hash_rejected(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _BadHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            lan_cache.configure(
                enabled=True,
                port=self.port,
                peers=[f"http://127.0.0.1:{server.server_address[1]}"],
            )
            dest = self.base / "target" / "bad.bin"
            self.assertFalse(lan_cache.fetch(_sha1(PAYLOAD), dest, len(PAYLOAD)))
            self.assertFalse(dest.exists())
        finally:
            server.shutdown()
            server.server_close()

    def test_dead_peer_cools_down_but_404_does_not(self) -> None:
        digest = self._seed_cache()
        lan_cache.configure(
            enabled=True,
            port=self.port,
            peers=[f"http://127.0.0.1:{self.port}"],
        )
        self.assertTrue(lan_cache.start())
        online = f"http://127.0.0.1:{self.port}"
        # 在线邻居没有这个文件：404 只算未命中，不进入冷却。
        self.assertFalse(lan_cache.fetch("0" * 40, self.base / "miss.bin", 0))
        self.assertNotIn(online, lan_cache._peer_down)

        dead_peer = f"http://127.0.0.1:{_free_port()}"
        lan_cache.configure(peers=[dead_peer])
        self.assertFalse(
            lan_cache.fetch(digest, self.base / "dead.bin", len(PAYLOAD))
        )
        self.assertIn(dead_peer, lan_cache._peer_down)

        # 换邻居列表应清空冷却，重新探测。
        lan_cache.configure(peers=[online])
        self.assertEqual(lan_cache._peer_down, {})

    def test_peer_list_sanitized(self) -> None:
        lan_cache.configure(
            peers="ftp://ignore, http://192.168.1.2:39271/, "
            "http://192.168.1.2:39271, javascript:alert(1)"
        )
        self.assertEqual(lan_cache.peers(), ["http://192.168.1.2:39271"])


if __name__ == "__main__":
    unittest.main()
