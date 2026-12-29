"""本地下载性能基准，不访问外网。

用本地回环 HTTP 服务模拟正常线路、慢速/断流线路和镜像回退，覆盖
下载器最常用的几条路径：

- 单个大文件分段下载；
- 100 个小文件批量下载；
- 主线路 404、镜像回退；
- 传输中途断开后的断点续传；
- 内容缓存命中（硬链接复用）。

真实运营商网络、Minecraft 原版安装和 Paper 首次启动无法在本地模拟，
这些场景需要在 Windows 上用真实网络另行测量，本脚本不会伪造结果。

用法：
    python tools/bench_download.py
    python tools/bench_download.py --json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from darkitten import (  # noqa: E402
    content_cache,
    download_telemetry,
    downloader,
    host_stats,
    net_tune,
    scheduler,
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _BenchHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        server: "_BenchServer" = self.server  # type: ignore[assignment]
        path = urlsplit(self.path).path
        with server.lock:
            server.requests += 1
        if path == "/dead":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        payload = server.files.get(path)
        if payload is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        start = 0
        end = len(payload) - 1
        header = self.headers.get("Range") or ""
        match = re.match(r"bytes=(\d+)-(\d*)", header)
        if match:
            start = int(match.group(1))
            if match.group(2):
                end = min(end, int(match.group(2)))
        body = payload[start : end + 1]

        drop = False
        with server.lock:
            if server.drop_once:
                server.drop_once = False
                drop = True

        if drop:
            # 只发前 2 MiB 就断开，模拟 CDN 中途重置连接。
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            partial = body[: 2 * 1024 * 1024]
            try:
                self.wfile.write(partial)
                self.wfile.flush()
            except OSError:
                pass
            self.close_connection = True
            return

        status = 206 if match else 200
        self.send_response(status)
        if status == 206:
            self.send_header(
                "Content-Range", f"bytes {start}-{end}/{len(payload)}"
            )
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass


class _BenchServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", _free_port()), _BenchHandler)
        self.files: dict[str, bytes] = {}
        self.lock = threading.Lock()
        self.requests = 0
        self.drop_once = False

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server_port}{path}"


def _payload(size: int, salt: bytes = b"dkl-bench") -> bytes:
    block = (salt + bytes(range(256))) * (size // 264 + 1)
    return block[:size]


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _mbps(size: int, seconds: float) -> float:
    return size / max(0.001, seconds) / 1024 / 1024


def _fast_profile() -> None:
    net_tune._profile = net_tune.NetProfile(level="fast", updated=0.0)
    net_tune._profiled_at = time.time()
    net_tune._disk_loaded = True


def _quiet_runtime() -> None:
    """基准期间不写主机统计与网络档位缓存。"""
    host_stats_note_ttfb = host_stats.note_ttfb
    host_stats_note_download = host_stats.note_download
    host_stats_note_failure = host_stats.note_failure
    ensure_profile = net_tune.ensure_profile
    note_failure = net_tune.note_failure
    note_success = net_tune.note_success
    net_tune.ensure_profile = lambda *a, **k: None
    net_tune.note_failure = lambda *a, **k: None
    net_tune.note_success = lambda *a, **k: None
    host_stats.note_ttfb = lambda *a, **k: None
    host_stats.note_download = lambda *a, **k: None
    host_stats.note_failure = lambda *a, **k: None
    _fast_profile()

    def restore() -> None:
        net_tune.ensure_profile = ensure_profile
        net_tune.note_failure = note_failure
        net_tune.note_success = note_success
        host_stats.note_ttfb = host_stats_note_ttfb
        host_stats.note_download = host_stats_note_download
        host_stats.note_failure = host_stats_note_failure

    return restore


def _row(
    name: str,
    size: int,
    seconds: float,
    ok: bool,
    note: str = "",
) -> dict:
    return {
        "scenario": name,
        "bytes": size,
        "seconds": round(seconds, 3),
        "mbps": round(_mbps(size, seconds), 2),
        "ok": ok,
        "note": note,
    }


def run(keep_files: bool = False) -> dict:
    restore = _quiet_runtime()
    scheduler.configure("speed")
    temp = tempfile.TemporaryDirectory()
    base = Path(temp.name)
    content_cache.configure(enabled=False, root=base / "cache", limit_mb=0)
    server = _BenchServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    rows: list[dict] = []
    try:
        # 1. 单个大文件，8 条连接。
        large = _payload(32 * 1024 * 1024, b"dkl-large")
        server.files["/large.bin"] = large
        dest = base / "large.bin"
        download_telemetry.reset()
        started = time.perf_counter()
        written = downloader.download_to_file(
            server.url("/large.bin"),
            dest,
            sha1=_sha1(large),
            size=len(large),
            connections=8,
            timeout=10,
        )
        elapsed = time.perf_counter() - started
        rows.append(
            _row(
                "单个大文件（8 连接）",
                written,
                elapsed,
                dest.read_bytes() == large,
                f"请求 {server.requests} 次",
            )
        )

        # 2. 100 个小文件，8 个任务并发。
        smalls: list[downloader.BatchDownload] = []
        expected_total = 0
        for index in range(100):
            data = _payload(256 * 1024, f"dkl-small-{index}".encode())
            path = f"/small/{index}"
            server.files[path] = data
            expected_total += len(data)
            smalls.append(
                downloader.BatchDownload(
                    dest=base / "small" / f"{index}.bin",
                    urls=[server.url(path)],
                    sha1=_sha1(data),
                    size=len(data),
                    label=f"small-{index}",
                )
            )
        download_telemetry.reset()
        started = time.perf_counter()
        success, failures = downloader.download_batch(
            smalls,
            connections=4,
            max_workers=8,
            retry_delay=0,
            connection_budget=32,
            label="基准批量",
        )
        elapsed = time.perf_counter() - started
        rows.append(
            _row(
                "100 个小文件（8 任务）",
                expected_total,
                elapsed,
                success == 100 and not failures,
                f"成功 {success}/100",
            )
        )

        # 3. 主线路 404，镜像回退。
        mirror_data = _payload(8 * 1024 * 1024, b"dkl-mirror")
        server.files["/mirror.bin"] = mirror_data
        dest = base / "mirror.bin"
        started = time.perf_counter()
        downloader.download_to_file(
            server.url("/dead"),
            dest,
            urls=[server.url("/mirror.bin")],
            sha1=_sha1(mirror_data),
            size=len(mirror_data),
            connections=4,
            timeout=10,
        )
        elapsed = time.perf_counter() - started
        rows.append(
            _row(
                "主线路 404 · 镜像回退",
                len(mirror_data),
                elapsed,
                dest.read_bytes() == mirror_data,
            )
        )

        # 4. 中途断开后续传。
        resume_data = _payload(16 * 1024 * 1024, b"dkl-resume")
        server.files["/resume.bin"] = resume_data
        server.drop_once = True
        dest = base / "resume.bin"
        download_telemetry.reset()
        started = time.perf_counter()
        written = downloader.download_to_file(
            server.url("/resume.bin"),
            dest,
            sha1=_sha1(resume_data),
            size=len(resume_data),
            connections=1,
            timeout=10,
            patient=True,
        )
        elapsed = time.perf_counter() - started
        snap = download_telemetry.snapshot()
        rows.append(
            _row(
                "中途断开 · 断点续传",
                written,
                elapsed,
                dest.read_bytes() == resume_data,
                f"实收 {snap['download_bytes'] / 1024 / 1024:.1f} MB",
            )
        )

        # 5. 内容缓存命中（硬链接）。
        content_cache.configure(enabled=True, root=base / "cache", limit_mb=0)
        cache_source = base / "cache-source.bin"
        cache_source.write_bytes(resume_data)
        digest = _sha1(resume_data)
        entry = content_cache.ingest(
            cache_source, digest, size=len(resume_data), verify=True
        )
        if entry is None:
            rows.append(
                _row("内容缓存命中（30 次）", 0, 0.0, False, "缓存入库失败")
            )
        else:
            download_telemetry.reset()
            started = time.perf_counter()
            ok = True
            for index in range(30):
                target = base / "cache-hit" / f"{index}.bin"
                ok = ok and content_cache.materialize(
                    digest, target, len(resume_data)
                )
            elapsed = time.perf_counter() - started
            snap = download_telemetry.snapshot()
            rows.append(
                _row(
                    "内容缓存命中（30 次）",
                    len(resume_data) * 30,
                    elapsed,
                    ok and snap["cache_hits"] == 30,
                    f"节省 {snap['cache_bytes'] / 1024 / 1024:.1f} MB",
                )
            )
    finally:
        server.shutdown()
        server.server_close()
        restore()
        if not keep_files:
            shutil.rmtree(base, ignore_errors=True)
        temp.cleanup()
    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": "本地回环模拟，不含真实运营商网络",
        "rows": rows,
    }


def _print_table(result: dict) -> None:
    print(result["generated_at"], "·", result["mode"])
    print()
    print("场景 | 数据量 | 耗时 | 平均速度 | 结果")
    print("--- | ---: | ---: | ---: | ---")
    for row in result["rows"]:
        size = row["bytes"] / 1024 / 1024
        note = f"（{row['note']}）" if row["note"] else ""
        print(
            f"{row['scenario']} | {size:.1f} MB | {row['seconds']:.2f} s | "
            f"{row['mbps']:.1f} MB/s | "
            f"{'通过' if row['ok'] else '失败'}{note}"
        )
    print()
    print("真实运营商网络、原版安装与 Paper 首次启动：待验证。")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass
    parser = argparse.ArgumentParser(description="本地下载性能基准")
    parser.add_argument(
        "--json", action="store_true", help="输出 JSON，便于脚本对比"
    )
    parser.add_argument(
        "--keep", action="store_true", help="保留临时下载文件"
    )
    args = parser.parse_args()
    result = run(keep_files=args.keep)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_table(result)
    return 0 if all(row["ok"] for row in result["rows"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
