"""可选的局域网内容缓存。

同一局域网里的多台机器经常会下载同样的依赖库和 Mod。开启后，本机把
已经校验过的内容缓存通过 HTTP 分享给局域网，其它机器在联网下载前先按
SHA-1 问一圈，命中就直接复用，失败再走原来的互联网线路。

默认关闭；服务只监听局域网，不接收上传，也不会暴露账户令牌或完整 URL。
分享内容受第三方 Mod 许可证约束，只建议在信任的局域网内开启。
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import content_cache, download_telemetry
from .config import APP_NAME

DEFAULT_PORT = 39271
_RANGE_CHUNK = 1024 * 1024
# 局域网延迟通常只有几毫秒，3 秒足够握手；连不上就尽快回落互联网。
_FETCH_TIMEOUT = 3.0
_FETCH_TOTAL_TIMEOUT = 300.0
# 邻居连不上后冷却一段时间，避免每个文件都重新等超时。
_PEER_COOLDOWN = 120.0

_lock = threading.RLock()
_enabled = False
_port = DEFAULT_PORT
_peers: list[str] = []
_peer_down: dict[str, float] = {}
_server: ThreadingHTTPServer | None = None
_server_thread: threading.Thread | None = None


def configure(
    *,
    enabled: bool | None = None,
    port: int | None = None,
    peers: str | list[str] | None = None,
) -> None:
    global _enabled, _port, _peers
    with _lock:
        if enabled is not None:
            _enabled = bool(enabled)
        if port is not None:
            try:
                _port = max(1024, min(65535, int(port)))
            except (TypeError, ValueError):
                _port = DEFAULT_PORT
        if peers is not None:
            if isinstance(peers, str):
                values = peers.replace(";", ",").split(",")
            else:
                values = list(peers)
            cleaned: list[str] = []
            for value in values:
                text = str(value or "").strip().rstrip("/")
                parsed = urllib.parse.urlparse(text)
                if (
                    parsed.scheme in ("http", "https")
                    and parsed.hostname
                    and text not in cleaned
                ):
                    cleaned.append(text)
            _peers = cleaned[:16]
            # 冷却是针对旧邻居列表的，换了邻居就重新探测。
            _peer_down.clear()


def enabled() -> bool:
    with _lock:
        return _enabled


def port() -> int:
    with _lock:
        return _port


def peers() -> list[str]:
    with _lock:
        return list(_peers)


class _CacheRequestHandler(BaseHTTPRequestHandler):
    server_version = f"{APP_NAME}-LAN-Cache"

    def log_message(self, _format: str, *_args) -> None:  # noqa: A003
        # 不把每次请求写到 stderr，避免后台日志噪音。
        return

    def _send_json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "darkitten-lan-cache",
                    "files": content_cache.stats().get("files", 0),
                },
            )
            return
        if not parsed.path.startswith("/sha1/"):
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        digest = parsed.path.rsplit("/", 1)[-1].strip().lower()
        if len(digest) != 40 or any(ch not in "0123456789abcdef" for ch in digest):
            self._send_json(400, {"ok": False, "error": "bad hash"})
            return
        entry = content_cache.lookup(digest, verify=False)
        if entry is None:
            self._send_json(404, {"ok": False, "error": "not cached"})
            return
        try:
            size = entry.stat().st_size
        except OSError:
            self._send_json(404, {"ok": False, "error": "not cached"})
            return
        start = 0
        end = size - 1
        range_header = str(self.headers.get("Range") or "").strip()
        status = 200
        if range_header.startswith("bytes="):
            try:
                raw = range_header[len("bytes=") :].split(",")[0].strip()
                first, _, last = raw.partition("-")
                if first:
                    start = max(0, int(first))
                if last:
                    end = min(size - 1, int(last))
                if start > end or start >= size:
                    raise ValueError
                status = 206
            except (TypeError, ValueError):
                self._send_json(416, {"ok": False, "error": "bad range"})
                return
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with entry.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(_RANGE_CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


def start() -> bool:
    global _server, _server_thread
    if not enabled():
        return False
    with _lock:
        if _server is not None:
            return True
        try:
            server = ThreadingHTTPServer(("0.0.0.0", _port), _CacheRequestHandler)
            server.daemon_threads = True
        except OSError:
            return False
        _server = server
        _server_thread = threading.Thread(
            target=server.serve_forever,
            name="dkl-lan-cache",
            daemon=True,
        )
        _server_thread.start()
        return True


def stop() -> None:
    global _server, _server_thread
    with _lock:
        server = _server
        _server = None
        _server_thread = None
    if server is None:
        return
    try:
        server.shutdown()
        server.server_close()
    except Exception:
        pass


def restart() -> bool:
    stop()
    return start()


def _fetch_one(base: str, sha1: str, dest: Path, size: int) -> bool | None:
    """True 命中；False 邻居在线但没有这个文件；None 邻居连不上。"""
    url = f"{base}/sha1/{sha1}"
    request = urllib.request.Request(
        url, headers={"User-Agent": f"{APP_NAME}/LAN-Cache"}
    )
    temp = dest.with_name(f".{dest.name}.lanpart")
    deadline = time.monotonic() + _FETCH_TOTAL_TIMEOUT
    try:
        with urllib.request.urlopen(request, timeout=_FETCH_TIMEOUT) as response:
            if getattr(response, "status", 200) != 200:
                return False
            expected = int(response.headers.get("Content-Length") or 0)
            if size and expected and expected != int(size):
                return False
            dest.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha1()
            written = 0
            with temp.open("wb") as out:
                while True:
                    if time.monotonic() > deadline:
                        raise TimeoutError("LAN cache timeout")
                    chunk = response.read(_RANGE_CHUNK)
                    if not chunk:
                        break
                    out.write(chunk)
                    digest.update(chunk)
                    written += len(chunk)
            if size and written != int(size):
                return False
            if digest.hexdigest().lower() != sha1:
                return False
            os.replace(temp, dest)
            content_cache.ingest(dest, sha1, size=written)
            return True
    except urllib.error.HTTPError:
        # 邻居有响应，只是没有这个文件，不应冷却。
        return False
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        return None
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def fetch(sha1: str, dest: Path | str, size: int = 0) -> bool:
    """按 SHA-1 从局域网邻居取文件；失败时返回 False，不抛异常。"""
    if not enabled():
        return False
    digest = str(sha1 or "").strip().lower()
    if len(digest) != 40 or any(ch not in "0123456789abcdef" for ch in digest):
        return False
    destination = Path(dest)
    now = time.monotonic()
    for base in peers():
        with _lock:
            if _peer_down.get(base, 0.0) > now:
                continue
        result = _fetch_one(base, digest, destination, int(size or 0))
        if result:
            with _lock:
                _peer_down.pop(base, None)
            try:
                actual = destination.stat().st_size
            except OSError:
                actual = int(size or 0)
            download_telemetry.note_lan_hit(actual)
            return True
        if result is None:
            with _lock:
                _peer_down[base] = time.monotonic() + _PEER_COOLDOWN
    return False
