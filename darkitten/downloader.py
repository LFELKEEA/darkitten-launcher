from __future__ import annotations

import contextlib
import hashlib
import http.client
import io
import json
import os
import queue
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import APP_VERSION
from .stage_timing import format_duration
from . import (
    content_cache,
    download_telemetry,
    host_stats,
    lan_cache,
    mirrors,
    net_tune,
    scheduler,
    sources,
)

USER_AGENT = f"DarkittenLauncher/{APP_VERSION} (Minecraft Launcher)"
# 16 KiB 一块：HTTPResponse.read(n) 必须攒满 n 字节才返回，读块越大，
# 慢速连接上“按窗口统计速率”的粒度就越粗。256 KiB 在 20 KB/s 的滴流
# 线路上要 12.8 秒才返回第一块，低速判定会被拖到十几秒之后。16 KiB
# 在同样速度下 0.8 秒就能拿到一块，既不影响快速线路的吞吐（底层仍是
# 缓冲读），又能让看门狗和低速窗口及时工作。
CHUNK_SIZE = 16 * 1024
MIN_SEGMENT_SIZE = 1024 * 1024
MIN_CONNECTION_SIZE = 512 * 1024
# 小于该大小的单流文件不写 .part.json：断点信息对几百 KB 的文件价值很低，
# 而安装原版时几千个资源文件每个都写一次 JSON 再删掉，在 Windows 上会被
# 文件创建和实时扫描拖慢不少。
META_MIN_SIZE = 512 * 1024
DEFAULT_TIMEOUT = 8.0
DEFAULT_STALL_TIMEOUT = 10.0

# 动态分片（参考 PCL2 的 TryBeginThread）：空闲线程从剩余量最大的分片
# 尾部切走 40% 继续下载，慢分片不会拖住整个文件。只有大文件才启用，
# 小文件静态等分的收益已经够用，没必要多付一层调度开销。
# MAX_SEGMENTS 是断点文件允许的最大区间数：动态切分会追加区间，用完后
# 停止切分而不是让 .part.json 无限制膨胀。
MAX_SEGMENTS = 64
DYNAMIC_SPLIT_MIN_FILE = 16 * 1024 * 1024
# 剩余量低于该值就不再切。1MB 配合 MIN_CONNECTION_SIZE=512KB 的切分下限：
# 16 线程下 55MB 的文件每段约 3.4MB，也能把慢段尾部一层层切走。
DYNAMIC_SPLIT_MIN_REMAIN = 1024 * 1024
DYNAMIC_SPLIT_RATIO = 0.4
# 分段线路全部失败时，不超过该大小的文件直接退回单流整文件下载：
# Mod/光影包这类小文件用单连接往往反而能传完，也不会因某条线路被
# CDN 限速而永远卡住。大文件保留分片断点，避免几十 MB 的进度作废。
SEGMENT_FALLBACK_MAX = 64 * 1024 * 1024

# HTTP 长连接池。urllib 每发起一个请求都会重新完成一次 TCP + TLS 握手，
# 安装原版时几千个资源文件会因此浪费大量时间；这里按主机复用连接。
_IDLE_TTL = 45.0
_MAX_IDLE_PER_HOST = 32
_MAX_IDLE_TOTAL = 128
_MAX_DRAIN = 256 * 1024

BytesCallback = Callable[[int, int], None]
ProgressCallback = Callable[[int, str], None]
LogCallback = Callable[[str], None]

_pool_lock = threading.Lock()
_idle_pool: dict[
    tuple[str, str, int], list[tuple[http.client.HTTPConnection, float]]
] = {}
_idle_total = 0
_last_purge = 0.0
_ssl_context: ssl.SSLContext | None = None
_ssl_lock = threading.Lock()
_proxy_cache: dict[str, str] | None = None


class DownloadCancelled(Exception):
    """用户主动取消下载。"""


class TransferError(Exception):
    """网络传输或校验失败。"""


class RouteTooSlow(TransferError):
    """当前线路慢到不值得等待，调用方应尽快换下一条线路。

    dead=True 表示一个窗口内几乎没有数据（死线路）；否则是连续两个
    低速窗口后的主动换线。调用方在外层按线路逐个尝试时捕获它即可
    立刻换路，不必把 8 次滴流预算全耗在同一条坏线路上。
    """

    def __init__(self, message: str, *, dead: bool = False) -> None:
        super().__init__(message)
        self.dead = dead


class RangeUnsupported(Exception):
    """服务器没有按 Range 请求返回分段内容。"""


def _get_ssl_context() -> ssl.SSLContext:
    global _ssl_context
    if _ssl_context is None:
        with _ssl_lock:
            if _ssl_context is None:
                _ssl_context = ssl.create_default_context()
    return _ssl_context


def _proxy_configured(scheme: str) -> bool:
    """代理环境下继续走 urllib，避免绕过用户系统代理。"""
    global _proxy_cache
    if _proxy_cache is None:
        try:
            _proxy_cache = {
                str(key).lower(): str(value)
                for key, value in urllib.request.getproxies().items()
                if value
            }
        except Exception:
            _proxy_cache = {}
    return bool(_proxy_cache.get(scheme) or _proxy_cache.get("all"))


def _new_connection(
    scheme: str, host: str, port: int, timeout: float
) -> http.client.HTTPConnection:
    if scheme == "https":
        return http.client.HTTPSConnection(
            host, port, timeout=timeout, context=_get_ssl_context()
        )
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _tune_socket(conn: http.client.HTTPConnection) -> None:
    """降低小包延迟，避免多连接下载时被 Nagle 算法合并。"""
    sock = getattr(conn, "sock", None)
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass


def _purge_stale(now: float) -> None:
    global _idle_total, _last_purge
    if now - _last_purge < 15.0:
        return
    _last_purge = now
    for key in list(_idle_pool):
        entries = _idle_pool.get(key) or []
        keep: list[tuple[http.client.HTTPConnection, float]] = []
        for conn, stamp in entries:
            if now - stamp <= _IDLE_TTL and conn.sock is not None:
                keep.append((conn, stamp))
            else:
                try:
                    conn.close()
                except Exception:
                    pass
                _idle_total -= 1
        if keep:
            _idle_pool[key] = keep
        else:
            _idle_pool.pop(key, None)


def _acquire_connection(
    scheme: str,
    host: str,
    port: int,
    timeout: float,
    force_new: bool = False,
) -> tuple[http.client.HTTPConnection, tuple[str, str, int], bool]:
    global _idle_total
    key = (scheme, host, port)
    now = time.time()
    conn: http.client.HTTPConnection | None = None
    if not force_new:
        with _pool_lock:
            _purge_stale(now)
            entries = _idle_pool.get(key)
            while entries:
                candidate, stamp = entries.pop()
                if now - stamp <= _IDLE_TTL and candidate.sock is not None:
                    conn = candidate
                    _idle_total -= 1
                    break
                try:
                    candidate.close()
                except Exception:
                    pass
                _idle_total -= 1
            if entries is not None and not entries:
                _idle_pool.pop(key, None)

    if conn is None:
        return _new_connection(scheme, host, port, timeout), key, True

    conn.timeout = timeout
    try:
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
    except OSError:
        pass
    return conn, key, False


def _release_connection(
    key: tuple[str, str, int], conn: http.client.HTTPConnection
) -> None:
    global _idle_total
    if conn.sock is None:
        try:
            conn.close()
        except Exception:
            pass
        return
    with _pool_lock:
        entries = _idle_pool.setdefault(key, [])
        if _idle_total >= _MAX_IDLE_TOTAL or len(entries) >= _MAX_IDLE_PER_HOST:
            try:
                conn.close()
            except Exception:
                pass
            if not entries:
                _idle_pool.pop(key, None)
            return
        entries.append((conn, time.time()))
        _idle_total += 1


class _DownloadGuard:
    """取消或长时间收不到数据时，主动断开当前下载的响应。

    socket 的 timeout 只约束单次 recv；服务端如果每隔几十秒挤一点数据，
    连接可以一直挂着。这里用独立线程盯着“最后一次收到数据”的时间，
    超时或用户取消时关闭响应，让阻塞中的 read 立刻抛错返回。
    """

    def __init__(
        self,
        cancel_event: threading.Event | None,
        stall_timeout: float = DEFAULT_STALL_TIMEOUT,
    ) -> None:
        self.cancel_event = cancel_event
        self.stall_timeout = max(0.0, float(stall_timeout))
        self._lock = threading.Lock()
        self._responses: set[_GuardedResponse] = set()
        self._last_activity = time.monotonic()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._watch, name="dkl-download-guard", daemon=True
        )
        self._thread.start()

    def touch(self) -> None:
        self._last_activity = time.monotonic()

    def register(self, response: "_GuardedResponse") -> None:
        with self._lock:
            self._responses.add(response)
        self.touch()
        if self.cancel_event is not None and self.cancel_event.is_set():
            self._abort()

    def unregister(self, response: "_GuardedResponse") -> None:
        with self._lock:
            self._responses.discard(response)

    def stop(self) -> None:
        self._stop.set()

    def _watch(self) -> None:
        while not self._stop.wait(0.25):
            if self.cancel_event is not None and self.cancel_event.is_set():
                self._abort()
                return
            if (
                self.stall_timeout > 0
                and time.monotonic() - self._last_activity
                >= self.stall_timeout
            ):
                self._last_activity = time.monotonic()
                self._abort()

    def _abort(self) -> None:
        with self._lock:
            responses = list(self._responses)
        for response in responses:
            try:
                response.abort()
            except Exception:
                pass


def _response_socket(response, depth: int = 0):
    """从 urllib / http.client 响应里找出底层 socket。

    走系统代理时响应是 urllib 的原生对象，没有 abort()；看门狗只能
    通过 shutdown 底层 socket 才能真正打断阻塞中的 recv。这里按
    fp / raw / _sock 逐层查找，找不到就返回 None 交给上层回退。
    """
    if response is None or depth > 5:
        return None
    for name in ("_sock", "sock"):
        sock = getattr(response, name, None)
        if sock is not None and hasattr(sock, "shutdown"):
            return sock
    for name in ("fp", "_fp", "raw"):
        child = getattr(response, name, None)
        if child is None or child is response:
            continue
        found = _response_socket(child, depth + 1)
        if found is not None:
            return found
    return None


class _GuardedResponse:
    """给下载响应加一层代理，关闭时自动从看门狗注销。"""

    def __init__(self, response, guard: _DownloadGuard) -> None:
        self._response = response
        self._guard = guard
        self._closed = False
        guard.register(self)

    @property
    def status(self) -> int:
        return int(getattr(self._response, "status", 200) or 200)

    @property
    def headers(self):
        return self._response.headers

    @property
    def reason(self) -> str:
        return str(getattr(self._response, "reason", "") or "")

    @property
    def url(self) -> str:
        return str(getattr(self._response, "url", "") or "")

    def geturl(self) -> str:
        return self._response.geturl()

    def read(self, amt: int | None = None) -> bytes:
        return self._response.read(amt)

    def readinto(self, buffer) -> int:
        return self._response.readinto(buffer)

    def isclosed(self) -> bool:
        return self._response.isclosed()

    def __enter__(self) -> "_GuardedResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._guard.unregister(self)
        try:
            self._response.close()
        except Exception:
            pass

    def abort(self) -> None:
        """看门狗专用：立即断开，不做连接回收和剩余数据排空。"""
        if self._closed:
            return
        self._closed = True
        self._guard.unregister(self)
        abort = getattr(self._response, "abort", None)
        if callable(abort):
            abort()
            return
        # 系统代理走 urllib 原生响应，没有 abort()。先关底层 socket，
        # 否则 close() 会等缓冲读锁，打断不了阻塞在 recv 上的工作线程。
        sock = _response_socket(self._response)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
            return
        try:
            self._response.close()
        except Exception:
            pass


class _PooledResponse:
    """把 http.client 响应包装成与 urllib 响应相近的上下文对象。"""

    def __init__(
        self,
        conn: http.client.HTTPConnection,
        resp: http.client.HTTPResponse,
        key: tuple[str, str, int],
        url: str,
    ) -> None:
        self._conn: http.client.HTTPConnection | None = conn
        self._resp = resp
        self._key = key
        self._url = url
        self._closed = False
        _tune_socket(conn)

    @property
    def status(self) -> int:
        return int(getattr(self._resp, "status", 200) or 200)

    @property
    def headers(self):
        return self._resp.headers

    @property
    def reason(self) -> str:
        return str(getattr(self._resp, "reason", "") or "")

    @property
    def url(self) -> str:
        return self._url

    def geturl(self) -> str:
        return self._url

    def read(self, amt: int | None = None) -> bytes:
        return self._resp.read(amt)

    def readinto(self, buffer) -> int:
        return self._resp.readinto(buffer)

    def isclosed(self) -> bool:
        return self._resp.isclosed()

    def __enter__(self) -> "_PooledResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        resp = self._resp
        conn = self._conn
        self._conn = None
        reusable = False
        try:
            if resp.isclosed():
                reusable = not resp.will_close
            else:
                length = getattr(resp, "length", None)
                if length is not None and length <= _MAX_DRAIN:
                    resp.read()
                    reusable = resp.isclosed() and not resp.will_close
                else:
                    resp.close()
        except Exception:
            reusable = False

        if conn is None:
            return
        if reusable and conn.sock is not None:
            _release_connection(self._key, conn)
        else:
            try:
                resp.close()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

    def abort(self) -> None:
        """不排空剩余数据，直接关掉响应与连接，供取消看门狗调用。"""
        if self._closed:
            return
        self._closed = True
        conn = self._conn
        self._conn = None
        # 只 shutdown 底层 socket，不能先 resp.close()：响应正被工作线程
        # 阻塞读取时，close() 会等待同一把缓冲读锁，看门狗反而被卡住。
        sock = getattr(conn, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
            # HTTPConnection.close() 会去关共享的 buffered reader，工作线程
            # 正阻塞在它上面时同样会死锁；这里只摘掉 socket 引用即可。
            try:
                conn.sock = None
            except Exception:
                pass


def _urllib_open(url: str, timeout: float, headers: dict[str, str]):
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)


def _pooled_open(url: str, timeout: float, headers: dict[str, str]):
    if not url.isascii():
        return _urllib_open(url, timeout, headers)

    current = url
    for _redirect in range(6):
        parts = urllib.parse.urlsplit(current)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https"):
            return _urllib_open(current, timeout, headers)
        host = parts.hostname
        if not host:
            raise ValueError(f"无效的下载地址：{current}")
        port = parts.port or (443 if scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query

        conn, key, fresh = _acquire_connection(scheme, host, port, timeout)
        resp: http.client.HTTPResponse | None = None
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                break
            except (http.client.HTTPException, OSError) as exc:
                last_error = exc
                try:
                    conn.close()
                except Exception:
                    pass
                # 只对“从池里取出的旧连接”做一次换新重试；新连接本身
                # 失败时直接交给上层重试，避免超时被成倍放大。
                if attempt >= 1 or fresh:
                    raise
                conn, key, fresh = _acquire_connection(
                    scheme, host, port, timeout, force_new=True
                )
        if resp is None:
            raise last_error or OSError("无法建立连接")

        status = int(getattr(resp, "status", 200) or 200)
        if status in (301, 302, 303, 307, 308):
            location = resp.getheader("Location")
            wrapper = _PooledResponse(conn, resp, key, current)
            wrapper.close()
            if not location:
                raise urllib.error.URLError("服务器返回了空的重定向地址")
            current = urllib.parse.urljoin(current, location)
            continue

        if status >= 400:
            body = b""
            try:
                body = resp.read(65536)
            except Exception:
                pass
            error_headers = resp.headers
            reason = str(getattr(resp, "reason", "") or "")
            wrapper = _PooledResponse(conn, resp, key, current)
            wrapper.close()
            raise urllib.error.HTTPError(
                current, status, reason, error_headers, io.BytesIO(body)
            )

        return _PooledResponse(conn, resp, key, current)

    raise urllib.error.URLError("重定向次数过多")


def http_open(
    url: str,
    timeout: float = 30,
    headers: dict[str, str] | None = None,
    guard: _DownloadGuard | None = None,
):
    merged = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Connection": "keep-alive",
    }
    if headers:
        merged.update(headers)
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme in ("http", "https") and not _proxy_configured(scheme):
        response = _pooled_open(url, timeout, merged)
    else:
        response = _urllib_open(url, timeout, merged)
    if guard is not None:
        return _GuardedResponse(response, guard)
    return response


@contextlib.contextmanager
def _limited_http_open(
    url: str,
    *,
    limiter: threading.BoundedSemaphore | None = None,
    cancel_event: threading.Event | None = None,
    **kwargs,
):
    """按批次预算申请一个连接名额，响应关闭后再释放。

    整合包会把多个文件同时交给下载器，单个文件又可能开分段连接；
    没有总预算时，24 个工作线程 × 每个 8 条连接会瞬间打出上百个
    socket，反而让每条连接都变慢。

    有取消信号时用小超时循环申请名额，等待期间也能及时响应暂停或
    取消；没有取消信号的调用点保持原来的无限等待语义。
    """
    acquired = False
    try:
        if limiter is not None:
            if cancel_event is None:
                limiter.acquire()
            else:
                while not limiter.acquire(timeout=0.25):
                    if cancel_event.is_set():
                        raise DownloadCancelled()
                if cancel_event.is_set():
                    raise DownloadCancelled()
            acquired = True
        with http_open(url, **kwargs) as response:
            yield response
    finally:
        if acquired:
            limiter.release()


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelled()


def _url_candidates(urls: str | list[str] | tuple[str, ...]) -> list[str]:
    """把单个地址或地址列表规整成去重后的列表。"""
    if isinstance(urls, str):
        raw = [urls]
    else:
        raw = list(urls or [])
    result: list[str] = []
    seen: set[str] = set()
    for url in raw:
        text = str(url or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _probe_once(
    url: str,
    cancel_event: threading.Event | None,
    guard: _DownloadGuard | None,
    limiter: threading.BoundedSemaphore | None,
) -> tuple[int, bool]:
    with _limited_http_open(
        url,
        limiter=limiter,
        cancel_event=cancel_event,
        timeout=net_tune.manifest_timeout(),
        headers={"Range": "bytes=0-0"},
        guard=guard,
    ) as resp:
        status = int(getattr(resp, "status", 200) or 200)
        total = 0
        content_range = str(resp.headers.get("Content-Range") or "")
        match = re.match(r"bytes\s+\d+-\d+/(\d+)", content_range)
        if match:
            total = int(match.group(1))
        elif status == 200:
            total = int(resp.headers.get("Content-Length") or 0)
        accept_ranges = (
            str(resp.headers.get("Accept-Ranges") or "").lower() == "bytes"
        )
        if status == 206:
            try:
                resp.read(1)
                if guard is not None:
                    guard.touch()
            except Exception:
                pass
        return total, accept_ranges or status == 206


def _probe(
    urls: str | list[str],
    cancel_event: threading.Event | None,
    guard: _DownloadGuard | None = None,
    limiter: threading.BoundedSemaphore | None = None,
) -> tuple[int, bool]:
    """探测文件大小与是否支持 Range；失败时返回未知大小。

    单条线路沿用两次短重试。多条候选时并行探测：官方 Maven 这类线路
    挂起时不会先把两轮超时耗完才轮到镜像，哪条线路先返回支持 Range
    的结果就用哪条。
    """
    candidates = _url_candidates(urls)
    if not candidates:
        return 0, False
    if len(candidates) == 1:
        for attempt in range(2):
            _check_cancel(cancel_event)
            try:
                return _probe_once(
                    candidates[0], cancel_event, guard, limiter
                )
            except DownloadCancelled:
                raise
            except Exception:
                # 换下一个线路前给第一次失败留一点喘息时间；
                # 第二次失败直接放弃，不在同一条死线路上耗着。
                if attempt == 0:
                    time.sleep(0.3)
        return 0, False

    results: queue.Queue[tuple[str, tuple[int, bool] | None]] = queue.Queue()
    stop = threading.Event()

    def worker(url: str) -> None:
        for attempt in range(2):
            if stop.is_set() or (
                cancel_event is not None and cancel_event.is_set()
            ):
                return
            try:
                info = _probe_once(url, cancel_event, guard, limiter)
            except DownloadCancelled:
                results.put(("cancel", None))
                return
            except Exception:
                if attempt == 0:
                    time.sleep(0.3)
                continue
            results.put(("ok", info))
            return
        results.put(("fail", None))

    for url in candidates:
        threading.Thread(
            target=worker, args=(url,), daemon=True, name="download-probe"
        ).start()

    timeout = net_tune.manifest_timeout()
    deadline = time.monotonic() + timeout * 2 + 1.0
    grace_until = 0.0
    finished = 0
    best: tuple[int, bool] | None = None
    while finished < len(candidates):
        now = time.monotonic()
        if now >= deadline or (grace_until and now >= grace_until):
            break
        try:
            kind, info = results.get(timeout=min(0.25, deadline - now))
        except queue.Empty:
            continue
        if kind == "cancel":
            stop.set()
            raise DownloadCancelled()
        finished += 1
        if kind != "ok" or info is None:
            continue
        if info[1] and info[0] > 0:
            stop.set()
            return info
        if best is None or (info[0] > 0 and best[0] <= 0):
            best = info
        if grace_until <= 0:
            # 已有可用结果，再给别的线路 2.5 秒看看能否分段下载。
            grace_until = time.monotonic() + 2.5
    stop.set()
    if best is not None:
        return best
    return 0, False


def _segment_path(part: Path, index: int) -> Path:
    return part.with_name(f"{part.name}.seg{index}")


def _segment_count(total: int, connections: int) -> int:
    """初始分段数：不超过请求的连接数和 MAX_SEGMENTS，且每段至少 512KB。"""
    if total <= 0 or connections <= 1:
        return 1
    return max(
        2, min(MAX_SEGMENTS, connections, total // MIN_CONNECTION_SIZE)
    )


def _remove_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _sha1_file(path: Path, limit: int = 0) -> str:
    """计算文件 SHA-1；limit>0 时只读前 limit 字节（用于快速比对大小相同的小文件）。"""
    digest = hashlib.sha1()
    remaining = int(limit or 0)
    try:
        with Path(path).open("rb") as fp:
            while True:
                size = 1024 * 1024
                if remaining > 0:
                    size = min(size, remaining)
                chunk = fp.read(size)
                if not chunk:
                    break
                digest.update(chunk)
                if remaining > 0:
                    remaining -= len(chunk)
                    if remaining <= 0:
                        break
    except OSError:
        return ""
    return digest.hexdigest()


def _part_meta_path(part: Path) -> Path:
    return part.with_name(part.name + ".json")


def _load_part_meta(part: Path) -> dict:
    try:
        data = json.loads(_part_meta_path(part).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_part_meta(part: Path, payload: dict) -> None:
    path = _part_meta_path(part)
    try:
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temp.replace(path)
    except OSError:
        pass


def _remove_partial_state(part: Path) -> None:
    _remove_quietly(part)
    for index in range(MAX_SEGMENTS):
        _remove_quietly(_segment_path(part, index))
    _remove_quietly(_part_meta_path(part))


@dataclass
class _ResumePlan:
    mode: str
    total: int
    ranges: list[tuple[int, int, int]]


def _resume_plan(
    meta: dict, url: str, total: int, sha1: str
) -> _ResumePlan | None:
    """校验上次留下的 .part.json，决定能否沿用旧分段。

    断点原先以 URL 为身份；同一文件换了镜像（CDN / BMCLAPI）后虽然
    内容完全一致，旧版也会把整段进度作废。只有在 SHA-1 与文件大小
    都已知且完全一致时才允许跨线路复用，未知身份一律重下。
    """
    if not meta:
        return None
    meta_total = int(meta.get("size") or 0)
    meta_sha1 = str(meta.get("sha1") or "").lower()
    same_url = str(meta.get("url") or "") == str(url)
    if not same_url:
        same_identity = (
            bool(sha1)
            and bool(meta_sha1)
            and sha1.lower() == meta_sha1
            and bool(total)
            and bool(meta_total)
            and int(total) == int(meta_total)
        )
        if not same_identity:
            return None
    if total and meta_total and total != meta_total:
        return None
    if not total:
        total = meta_total
    if sha1 and meta_sha1 and sha1.lower() != meta_sha1:
        return None
    mode = str(meta.get("mode") or "single")
    if mode == "segments":
        raw_ranges = meta.get("ranges")
        if not isinstance(raw_ranges, list) or not raw_ranges:
            return None
        ranges: list[tuple[int, int, int]] = []
        for item in raw_ranges:
            try:
                index, start, end = (int(value) for value in item)
            except (TypeError, ValueError):
                return None
            if index < 0 or index >= MAX_SEGMENTS or start < 0 or end < start:
                return None
            if not total or end >= total:
                return None
            ranges.append((index, start, end))
        if not ranges:
            return None
        return _ResumePlan("segments", total, ranges)
    return _ResumePlan("single", total, [])


# 低速连接早断：连续这段时间内收到的数据低于阈值就断开重连。
# 参考 PCL2 的判定——数据包间隔超过 5 秒且速率低于 1 KB/s 时，
# 基本可以断定这条连接已经卡死，干等 stall 超时只会白耗时间。
SLOW_WINDOW_SECONDS = 5.0
SLOW_WINDOW_BYTES = 5 * 1024
# 滴流早断：有些线路并没有死，只是以几十 KB/s 挤数据，看门狗永远
# 等不到“无数据”，用户却会卡在最后一个文件上几十秒。这里按窗口
# 均速估算“按当前速度还要下多久”：剩余量越大，越值得断开换线；
# 快下完时（≤2 MiB）只拦真正的滴流，避免反复重连把收尾拖长。
SLOW_REMAINING_SECONDS = 45.0
SLOW_REMAINING_MIN_BYTES = 2 * 1024 * 1024
# 整文件总速率低于该值才认为线路明显偏慢；多分段下载按连接数摊薄，
# 4/8 个分段时单段门槛自动降低，正常波动不会被当成滴流。
SLOW_RATE_TOTAL = 384 * 1024
SLOW_RATE_FLOOR = 12 * 1024
# 小文件（剩余 ≤2 MiB）没有“剩余时间”可算，用绝对下限兜底。
SLOW_SMALL_RATE = 24 * 1024
# 同一次下载里最多主动断开这么多次。全部线路都慢时，反复换线只会
# 增加握手和退避开销；用满后本次下载不再做滴流早断，靠断点续传跑完。
SLOW_MAX_ABORTS = 8
# 外层已经准备好备用线路时（switch_on_slow），连续两个低速窗口就
# 放弃当前线路；一个窗口可能只是网络抖动，两个窗口足够确认滴流。
SWITCH_SLOW_ABORTS = 2


def _slow_rate_for(connections: int) -> float:
    """按连接数摊薄的低速门槛（字节/秒）。"""
    count = max(1, int(connections or 1))
    return max(float(SLOW_RATE_FLOOR), float(SLOW_RATE_TOTAL) / count)


def _connection_too_slow(
    rate: float, remaining: int, slow_rate: float
) -> bool:
    """窗口均速是否慢到值得断开换线。"""
    if rate <= 0 or remaining <= 0:
        return False
    if remaining <= SLOW_REMAINING_MIN_BYTES:
        return rate < SLOW_SMALL_RATE
    return (
        rate < slow_rate
        and remaining / rate > SLOW_REMAINING_SECONDS
    )


def _download_segment(
    urls: str | list[str],
    path: Path,
    start: int,
    end: int,
    cancel_event: threading.Event | None,
    on_bytes: Callable[[int], None],
    attempts: int = 0,
    guard: _DownloadGuard | None = None,
    timeout: float | None = None,
    preferred: int = 0,
    end_ref: list[int] | None = None,
    limiter: threading.BoundedSemaphore | None = None,
    slow_rate: float = 0.0,
    switch_on_slow: bool = False,
    patient: bool = False,
) -> None:
    # end_ref 是动态分片共享的单元素列表：别的线程切走尾部后会把终点
    # 改小，这里每读一块都重新取当前终点，绝不重复下载已切走的字节。
    attempts = max(1, int(attempts or net_tune.attempts()))
    timeout = float(timeout or net_tune.timeout())
    slow_rate = float(slow_rate) or float(SLOW_RATE_TOTAL)
    candidates = _url_candidates(urls)
    if not candidates:
        raise TransferError("没有可用的下载地址")
    failed_sources: set[int] = set()
    uses = 0
    # 滴流早断不消耗正常的线路重试预算，否则几条慢线路就能把
    # attempts 用完，最后报“分段下载失败”而不是让文件继续续传。
    max_uses = attempts * len(candidates) + SLOW_MAX_ABORTS
    slow_aborts = 0
    # patient=True 用于“已经没有备选线路”的最后一条：只放弃完全不动
    # 的死连接，滴流不管多慢都让它跑完，避免把本可成功的下载判失败。
    adaptive_slow = not patient
    last_error: Exception | None = None

    def target_end() -> int:
        return end_ref[0] if end_ref is not None else end

    while uses < max_uses:
        available = [
            index for index in range(len(candidates)) if index not in failed_sources
        ]
        if not available:
            # 所有线路都不支持分段下载，交给上层回退单流。
            raise RangeUnsupported()
        _check_cancel(cancel_event)
        url_index = available[(preferred + uses) % len(available)]
        url = candidates[url_index]
        uses += 1
        written = path.stat().st_size if path.exists() else 0
        expected = target_end() - start + 1
        if written > expected:
            _remove_quietly(path)
            written = 0
        if written >= expected:
            return
        request_started = time.monotonic()
        request_written = written
        ttfb_ms = 0.0
        try:
            request_start = start + written
            with _limited_http_open(
                url,
                limiter=limiter,
                cancel_event=cancel_event,
                timeout=timeout,
                headers={"Range": f"bytes={request_start}-{target_end()}"},
                guard=guard,
            ) as resp:
                if int(getattr(resp, "status", 200) or 200) != 206:
                    raise RangeUnsupported()
                content_range = str(resp.headers.get("Content-Range") or "")
                match = re.match(
                    r"bytes\s+(\d+)-(\d+)/(\d+|\*)", content_range
                )
                if match and int(match.group(1)) != request_start:
                    _remove_quietly(path)
                    raise TransferError("服务器返回了错误的分段范围")
                window_start = time.monotonic()
                window_bytes = 0
                with path.open("ab" if written else "wb") as fp:
                    while True:
                        _check_cancel(cancel_event)
                        current_end = target_end()
                        remaining = current_end - (start + written) + 1
                        if remaining <= 0:
                            break
                        chunk = resp.read(min(CHUNK_SIZE, remaining))
                        if not chunk:
                            break
                        if ttfb_ms <= 0.0:
                            # 首字节时间只统计建连+服务端响应，不含后续传输。
                            ttfb_ms = (
                                time.monotonic() - request_started
                            ) * 1000.0
                            host_stats.note_ttfb(url, ttfb_ms)
                        # 读的过程中终点可能又被切小，只保留仍属于本分片
                        # 的部分，超出的字节由切走它的线程去下载。
                        limit = target_end() - (start + written) + 1
                        if limit <= 0:
                            break
                        if len(chunk) > limit:
                            chunk = chunk[:limit]
                        fp.write(chunk)
                        written += len(chunk)
                        download_telemetry.note_download(len(chunk))
                        window_bytes += len(chunk)
                        if guard is not None:
                            guard.touch()
                        on_bytes(len(chunk))
                        now = time.monotonic()
                        elapsed = now - window_start
                        if elapsed >= SLOW_WINDOW_SECONDS:
                            if window_bytes < SLOW_WINDOW_BYTES:
                                raise RouteTooSlow(
                                    "连接速度过低，正在切换线路",
                                    dead=True,
                                )
                            remaining_now = target_end() - (
                                start + written
                            ) + 1
                            rate = window_bytes / max(0.001, elapsed)
                            if adaptive_slow and _connection_too_slow(
                                rate, remaining_now, slow_rate
                            ):
                                slow_aborts += 1
                                if slow_aborts >= SLOW_MAX_ABORTS:
                                    # 所有线路都慢：再换下去只是反复
                                    # 握手，关掉早断让当前线路跑完。
                                    adaptive_slow = False
                                raise RouteTooSlow(
                                    "连接速度过低，正在切换线路"
                                )
                            window_start = now
                            window_bytes = 0
            expected = target_end() - start + 1
            if written < expected:
                raise TransferError(
                    f"分段大小不一致（期望 {expected}，实际 {written}）"
                )
            host_stats.note_download(
                url,
                max(0, written - request_written),
                time.monotonic() - request_started,
                ttfb_ms,
            )
            return
        except DownloadCancelled:
            # 保留已写入的分段，下次可从这里继续。
            raise
        except RangeUnsupported:
            _remove_quietly(path)
            failed_sources.add(url_index)
            last_error = RangeUnsupported()
            continue
        except TransferError as exc:
            host_stats.note_failure(url, exc)
            # 外层按线路逐个尝试时，确认滴流后立刻抛回去换线路，
            # 不要把 8 次早断预算全耗在同一条慢线路上。
            if (
                switch_on_slow
                and isinstance(exc, RouteTooSlow)
                and (exc.dead or slow_aborts >= SWITCH_SLOW_ABORTS)
            ):
                raise
            # 范围异常时不要沿用可能已经损坏的分段，下一轮从头开始。
            if "错误的分段范围" in str(exc):
                _remove_quietly(path)
            last_error = exc
            if uses < max_uses:
                # 低速早断是主动换线，不需要长退避；普通传输错误
                # 才逐次拉长等待，避免对故障线路猛敲。
                if "速度过低" in str(exc):
                    time.sleep(0.15)
                else:
                    time.sleep(0.4 * min(3, uses))
        except Exception as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelled() from None
            host_stats.note_failure(url, exc)
            last_error = exc
            # 保留已写入的部分，下一次只补剩余字节，避免整段重下。
            if uses < max_uses:
                time.sleep(0.4 * min(3, uses))
    raise TransferError(f"分段下载失败：{last_error}")


class _SegTask:
    """动态分段调度中的一个下载区间。"""

    __slots__ = ("index", "start", "end_ref", "written")

    def __init__(self, index: int, start: int, end: int) -> None:
        self.index = index
        self.start = start
        self.end_ref = [end]
        self.written = 0

    @property
    def end(self) -> int:
        return self.end_ref[0]

    def remaining(self) -> int:
        return max(0, self.end - self.start + 1 - self.written)


class _CombinedCancel:
    """把外部取消与内部停止合并成一个可传给下载函数的取消信号。"""

    __slots__ = ("_events",)

    def __init__(self, *events: threading.Event) -> None:
        self._events = events

    def is_set(self) -> bool:
        return any(event.is_set() for event in self._events)


def _run_dynamic_segments(
    candidates: list[str],
    part: Path,
    ranges: list[tuple[int, int, int]],
    cancel_event: threading.Event,
    report: Callable[[int], None],
    *,
    guard: _DownloadGuard | None,
    timeout: float,
    meta_cb: Callable[[dict[int, list[int]]], None],
    threads: int,
    attempts: int = 0,
    limiter: threading.BoundedSemaphore | None = None,
    slow_rate: float = 0.0,
    switch_on_slow: bool = False,
    patient: bool = False,
) -> dict[int, list[int]]:
    """动态分片调度：空闲线程从剩余量最大的分片尾部切走 40%。

    参考 PCL2 的 TryBeginThread。每个线程先领一个初始分片，完成后如果
    别的分片还剩余很多，就从它的尾部切一块继续下载，直到所有分片都短
    到不值得切。切分会实时写回 .part.json，取消或崩溃后断点仍然有效。
    """
    lock = threading.Lock()
    meta_lock = threading.Lock()
    pending: list[_SegTask] = []
    for index, start, end in ranges:
        task = _SegTask(index, start, end)
        try:
            written = _segment_path(part, index).stat().st_size
        except OSError:
            written = 0
        task.written = min(max(0, written), end - start + 1)
        pending.append(task)
    active: dict[int, _SegTask] = {}
    all_ranges: dict[int, list[int]] = {
        index: [start, end] for index, start, end in ranges
    }
    next_index = max(index for index, _start, _end in ranges) + 1
    stop = threading.Event()
    first_error: list[BaseException] = []
    ended = _CombinedCancel(cancel_event, stop)

    def write_meta() -> None:
        # 快照与写盘必须在同一把锁里完成：两个线程同时切分时，如果旧
        # 快照比新快照更晚落盘，断点文件会漏掉区间，恢复后大小对不上。
        with meta_lock:
            with lock:
                snapshot = {
                    index: list(pair) for index, pair in all_ranges.items()
                }
            meta_cb(snapshot)

    def make_on_bytes(task: _SegTask) -> Callable[[int], None]:
        def on_bytes(count: int) -> None:
            with lock:
                task.written += count
            report(count)

        return on_bytes

    def try_split() -> _SegTask | None:
        nonlocal next_index
        with lock:
            best: _SegTask | None = None
            best_remaining = 0
            for task in active.values():
                remain = task.remaining()
                if remain > best_remaining:
                    best, best_remaining = task, remain
            if best is None or best_remaining < DYNAMIC_SPLIT_MIN_REMAIN:
                return None
            if next_index >= MAX_SEGMENTS:
                return None
            cut = min(
                int(best_remaining * DYNAMIC_SPLIT_RATIO),
                best_remaining - MIN_CONNECTION_SIZE,
            )
            if cut < MIN_CONNECTION_SIZE:
                return None
            new_end = best.end
            new_start = new_end - cut + 1
            best.end_ref[0] = new_start - 1
            all_ranges[best.index][1] = new_start - 1
            task = _SegTask(next_index, new_start, new_end)
            next_index += 1
            all_ranges[task.index] = [new_start, new_end]
            active[task.index] = task
        write_meta()
        return task

    def worker() -> None:
        while not stop.is_set():
            with lock:
                task = pending.pop(0) if pending else None
                if task is not None:
                    active[task.index] = task
            if task is None:
                task = try_split()
            if task is None:
                with lock:
                    busy = bool(active) and not stop.is_set()
                if not busy:
                    return
                # 还有分片在跑：它们结束后可能又让出可切的剩余量。
                time.sleep(0.05)
                continue
            try:
                _download_segment(
                    candidates,
                    _segment_path(part, task.index),
                    task.start,
                    task.end,
                    ended,
                    make_on_bytes(task),
                    attempts=attempts,
                    guard=guard,
                    timeout=timeout,
                    preferred=task.index,
                    end_ref=task.end_ref,
                    limiter=limiter,
                    slow_rate=slow_rate,
                    switch_on_slow=switch_on_slow,
                    patient=patient,
                )
            except DownloadCancelled:
                # 用户取消或别的线程已判失败；主线程统一收尾。
                return
            except BaseException as exc:  # noqa: BLE001 - 交给主线程统一抛出
                with lock:
                    if not first_error:
                        first_error.append(exc)
                stop.set()
                return
            finally:
                with lock:
                    active.pop(task.index, None)

    workers = max(1, min(int(threads), len(ranges)))
    threads_list = [
        threading.Thread(target=worker, name=f"dkl-seg-{i}", daemon=True)
        for i in range(workers)
    ]
    for thread in threads_list:
        thread.start()
    for thread in threads_list:
        thread.join()

    if first_error:
        if isinstance(first_error[0], RangeUnsupported):
            for index in all_ranges:
                _remove_quietly(_segment_path(part, index))
        raise first_error[0]
    if cancel_event.is_set():
        raise DownloadCancelled()
    return all_ranges


def _download_single(
    urls: str | list[str],
    part: Path,
    expected: int,
    cancel_event: threading.Event | None,
    on_bytes: Callable[[int], None],
    attempts: int = 0,
    guard: _DownloadGuard | None = None,
    timeout: float | None = None,
    limiter: threading.BoundedSemaphore | None = None,
    slow_rate: float = 0.0,
    switch_on_slow: bool = False,
    patient: bool = False,
) -> tuple[str, int]:
    attempts = max(1, int(attempts or net_tune.attempts()))
    timeout = float(timeout or net_tune.timeout())
    slow_rate = float(slow_rate) or float(SLOW_RATE_TOTAL)
    candidates = _url_candidates(urls)
    if not candidates:
        raise TransferError("没有可用的下载地址")
    last_error: Exception | None = None
    uses = 0
    max_uses = attempts * len(candidates) + SLOW_MAX_ABORTS
    slow_aborts = 0
    # patient=True：最后一条线路只放弃完全不动，不因滴流反复重连。
    adaptive_slow = not patient
    while uses < max_uses:
        _check_cancel(cancel_event)
        url = candidates[uses % len(candidates)]
        uses += 1
        written = part.stat().st_size if part.exists() else 0
        if expected and written > expected:
            _remove_quietly(part)
            written = 0
        digest = hashlib.sha1()
        if written:
            try:
                with part.open("rb") as existing:
                    while True:
                        chunk = existing.read(1024 * 1024)
                        if not chunk:
                            break
                        digest.update(chunk)
            except OSError:
                _remove_quietly(part)
                written = 0
                digest = hashlib.sha1()

        if expected and written == expected:
            # 取消可能刚好发生在最后一块写入之后，此时断点数据已经完整。
            # 直接进入校验与收尾，避免发送 bytes=<size>- 触发 HTTP 416。
            return digest.hexdigest(), written

        headers = {"Range": f"bytes={written}-"} if written else None
        mode = "ab" if written else "wb"
        request_started = time.monotonic()
        request_written = written
        ttfb_ms = 0.0
        try:
            with _limited_http_open(
                url,
                limiter=limiter,
                cancel_event=cancel_event,
                timeout=timeout,
                headers=headers,
                guard=guard,
            ) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                if written and status == 200:
                    # 服务器不支持断点续传，只能从头覆盖。
                    written = 0
                    mode = "wb"
                    digest = hashlib.sha1()
                elif written and status != 206:
                    raise TransferError(f"续传失败（HTTP {status}）")

                total = int(resp.headers.get("Content-Length") or 0)
                if status == 206:
                    content_range = str(
                        resp.headers.get("Content-Range") or ""
                    )
                    match = re.match(
                        r"bytes\s+\d+-\d+/(\d+)", content_range
                    )
                    if match:
                        expected = int(match.group(1))
                    elif total:
                        expected = written + total
                elif total and not expected:
                    expected = written + total

                window_start = time.monotonic()
                window_bytes = 0
                with part.open(mode) as fp:
                    while True:
                        _check_cancel(cancel_event)
                        chunk = resp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        if ttfb_ms <= 0.0:
                            ttfb_ms = (
                                time.monotonic() - request_started
                            ) * 1000.0
                            host_stats.note_ttfb(url, ttfb_ms)
                        fp.write(chunk)
                        digest.update(chunk)
                        written += len(chunk)
                        download_telemetry.note_download(len(chunk))
                        window_bytes += len(chunk)
                        if guard is not None:
                            guard.touch()
                        on_bytes(len(chunk))
                        if expected and written > expected:
                            raise TransferError("服务器返回了超出预期大小的数据")
                        now = time.monotonic()
                        elapsed = now - window_start
                        if elapsed >= SLOW_WINDOW_SECONDS:
                            if window_bytes < SLOW_WINDOW_BYTES:
                                raise RouteTooSlow(
                                    "连接速度过低，正在切换线路",
                                    dead=True,
                                )
                            remaining_now = (
                                max(0, expected - written) if expected else 0
                            )
                            rate = window_bytes / max(0.001, elapsed)
                            if adaptive_slow and _connection_too_slow(
                                rate, remaining_now, slow_rate
                            ):
                                slow_aborts += 1
                                if slow_aborts >= SLOW_MAX_ABORTS:
                                    adaptive_slow = False
                                raise RouteTooSlow(
                                    "连接速度过低，正在切换线路"
                                )
                            window_start = now
                            window_bytes = 0
            if expected and written != expected:
                raise TransferError(
                    f"文件大小不一致（期望 {expected}，实际 {written}）"
                )
            host_stats.note_download(
                url,
                max(0, written - request_written),
                time.monotonic() - request_started,
                ttfb_ms,
            )
            return digest.hexdigest(), written
        except DownloadCancelled:
            # 保留半截文件，配合 .part.json 在下次启动时继续下载。
            raise
        except Exception as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelled() from None
            if not isinstance(exc, RangeUnsupported):
                host_stats.note_failure(url, exc)
            # 外层按线路逐个尝试时，确认滴流后立刻抛回去换线路。
            if (
                switch_on_slow
                and isinstance(exc, RouteTooSlow)
                and (exc.dead or slow_aborts >= SWITCH_SLOW_ABORTS)
            ):
                raise
            last_error = exc
            if uses < max_uses:
                if "速度过低" in str(exc):
                    time.sleep(0.15)
                else:
                    time.sleep(0.4 * min(3, uses))
    raise TransferError(f"下载失败：{last_error}")


def _download_to_file_impl(
    url: str,
    dest: Path,
    *,
    urls: list[str] | None = None,
    sha1: str = "",
    size: int = 0,
    cancel_event: threading.Event | None = None,
    progress_cb: BytesCallback | None = None,
    connections: int | None = None,
    probe: bool | None = None,
    timeout: float | None = None,
    guard: _DownloadGuard | None = None,
    attempts: int | None = None,
    record_failure: bool = True,
    connection_limiter: threading.BoundedSemaphore | None = None,
    switch_on_slow: bool = False,
    patient: bool = False,
) -> int:
    """下载到目标文件，支持多连接分段、跨会话续传、取消与 SHA1 校验。

    urls 提供同一文件的备用线路（镜像），分段线程会在各条线路之间
    轮转，某条线路失败或卡死不会拖住整个文件；url 仍是断点续传的
    身份标识，必须保持稳定。

    probe 为 None（默认）时只在文件大小未知的情况下做一次 Range 探测；
    调用方已给出 size 时直接开始分段，可少一个网络往返。

    取消或网络失败时会保留 .part / .segN 和 .part.json，下次对同一
    URL 再次调用会自动从断点继续；只有 SHA1 校验失败才清理损坏数据。
    """
    cancel_event = cancel_event or threading.Event()
    candidates = _url_candidates([url, *(urls or [])])
    if not candidates:
        raise TransferError("没有可用的下载地址")
    # 参数没显式指定时按当前网络档位取：弱网少并发、长超时、多重试。
    timeout = float(timeout or net_tune.timeout())
    connections = net_tune.connections(6 if connections is None else connections)
    # 低速门槛按连接数摊薄：4 段下载时每段跑到总量的 1/4 就不算滴流。
    slow_rate = _slow_rate_for(connections)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    _check_cancel(cancel_event)

    total = int(size or 0)
    previous = _load_part_meta(part)
    plan = _resume_plan(previous, url, total, sha1)
    if plan is not None:
        total = total or plan.total
    elif previous:
        # URL、文件大小或校验值已变化，旧断点不能安全复用。
        _remove_partial_state(part)

    supports_range = False
    ranges: list[tuple[int, int, int]] = []
    segment_count = 1

    if plan is not None and plan.mode == "segments" and plan.ranges:
        # 沿用上次的分段布局，避免连接数变化导致断点作废。
        supports_range = True
        ranges = plan.ranges
        segment_count = len(ranges)
        keep = {index for index, _start, _end in ranges}
        for index in range(MAX_SEGMENTS):
            if index not in keep:
                _remove_quietly(_segment_path(part, index))
    elif plan is not None:
        segment_count = 1
    else:
        should_probe = (
            probe is True or (probe is None and total <= 0)
        ) and connections > 1 and (not total or total >= MIN_SEGMENT_SIZE)

        if should_probe:
            probed, supports_range = _probe(
                candidates, cancel_event, guard, connection_limiter
            )
            total = total or probed
            if not probed:
                supports_range = False
        elif total >= MIN_SEGMENT_SIZE and connections > 1:
            # 大文件且已知大小：直接尝试分段。若服务器不支持 Range，
            # 分段请求会立刻抛出 RangeUnsupported，再回退单流。
            supports_range = True
        _check_cancel(cancel_event)

        if supports_range and total >= MIN_SEGMENT_SIZE and connections > 1:
            count = _segment_count(total, int(connections))
            per_segment = (total + count - 1) // count
            for index in range(count):
                start = index * per_segment
                end = min(total - 1, start + per_segment - 1)
                if start > end:
                    break
                ranges.append((index, start, end))
            segment_count = len(ranges) or 1

    lock = threading.Lock()
    downloaded = 0
    last_report = [0.0]

    if segment_count > 1:
        for index, start, end in ranges:
            segment = _segment_path(part, index)
            try:
                written = segment.stat().st_size if segment.is_file() else 0
            except OSError:
                written = 0
            downloaded += min(max(0, written), end - start + 1)
    else:
        try:
            downloaded = part.stat().st_size if part.is_file() else 0
        except OSError:
            downloaded = 0
        if total:
            downloaded = min(downloaded, total)

    if segment_count > 1 or total <= 0 or total >= META_MIN_SIZE:
        _write_part_meta(
            part,
            {
                "url": str(url),
                "size": total,
                "sha1": str(sha1 or "").lower(),
                "mode": "segments" if segment_count > 1 else "single",
                "ranges": [list(item) for item in ranges],
            },
        )

    def report(count: int) -> None:
        nonlocal downloaded
        if count <= 0:
            return
        with lock:
            downloaded += count
            current = downloaded
            now = time.time()
            if progress_cb is None or (
                now - last_report[0] < 0.12 and current < total
            ):
                return
            last_report[0] = now
        if progress_cb is not None:
            progress_cb(current, total)

    def write_segment_meta(ranges_map: dict[int, list[int]]) -> None:
        """动态切分后立即刷新断点信息，崩溃/取消也不会丢新增区间。"""
        _write_part_meta(
            part,
            {
                "url": str(url),
                "size": total,
                "sha1": str(sha1 or "").lower(),
                "mode": "segments",
                "ranges": [
                    [index, pair[0], pair[1]]
                    for index, pair in sorted(ranges_map.items())
                ],
            },
        )

    if progress_cb is not None and downloaded > 0:
        progress_cb(downloaded, total)

    try:
        if segment_count > 1:
            try:
                dynamic = total >= DYNAMIC_SPLIT_MIN_FILE and len(ranges) >= 2
                if dynamic:
                    # 大文件走动态调度：空闲线程会从剩余量最大的分片
                    # 尾部切走 40%，慢分片不会拖住整个文件（PCL2 同款）。
                    final_ranges = _run_dynamic_segments(
                        candidates,
                        part,
                        ranges,
                        cancel_event,
                        report,
                        guard=guard,
                        timeout=timeout,
                        meta_cb=write_segment_meta,
                        # 断点恢复时区间可能达到 MAX_SEGMENTS，工作线程与
                        # 分段上限保持一致，用户选了 64 线程就真给 64。
                        threads=min(len(ranges), MAX_SEGMENTS),
                        attempts=attempts or 0,
                        limiter=connection_limiter,
                        slow_rate=slow_rate,
                        switch_on_slow=switch_on_slow,
                        patient=patient,
                    )
                    ranges = [
                        (index, pair[0], pair[1])
                        for index, pair in sorted(
                            final_ranges.items(), key=lambda item: item[1][0]
                        )
                    ]
                else:
                    with ThreadPoolExecutor(max_workers=len(ranges)) as pool:
                        futures = [
                            pool.submit(
                                _download_segment,
                                candidates,
                                _segment_path(part, index),
                                start,
                                end,
                                cancel_event,
                                report,
                                attempts=attempts or 0,
                                guard=guard,
                                timeout=timeout,
                                preferred=index,
                                limiter=connection_limiter,
                                slow_rate=slow_rate,
                                switch_on_slow=switch_on_slow,
                                patient=patient,
                            )
                            for index, start, end in ranges
                        ]
                        for future in futures:
                            future.result()
            except RangeUnsupported:
                for index, _start, _end in ranges:
                    _remove_quietly(_segment_path(part, index))
                segment_count = 1
                ranges = []
                _write_part_meta(
                    part,
                    {
                        "url": str(url),
                        "size": total,
                        "sha1": str(sha1 or "").lower(),
                        "mode": "single",
                        "ranges": [],
                    },
                )
                with lock:
                    downloaded = 0
            except DownloadCancelled:
                # 保留所有已写入的分段，供下次继续。
                raise
            except Exception:
                if total and total > SEGMENT_FALLBACK_MAX:
                    # 大文件网络中断：保留分段，下次断点续传。
                    raise
                # 小文件分段全部失败（常见于 CDN 对多连接限速/重置）：
                # 清掉分片，退回单流整文件重下一次。动态切分可能追加过
                # 区间，这里按上限全清，避免残留 .segN 干扰下一次。
                for index in range(MAX_SEGMENTS):
                    _remove_quietly(_segment_path(part, index))
                _remove_quietly(part)
                segment_count = 1
                ranges = []
                _write_part_meta(
                    part,
                    {
                        "url": str(url),
                        "size": total,
                        "sha1": str(sha1 or "").lower(),
                        "mode": "single",
                        "ranges": [],
                    },
                )
                with lock:
                    downloaded = 0

        if segment_count > 1:
            digest = hashlib.sha1()
            with part.open("wb") as out:
                # 动态切分会追加区间，合并顺序必须按起始偏移而不是编号。
                for index, _start, _end in sorted(ranges, key=lambda item: item[1]):
                    segment = _segment_path(part, index)
                    expected_len = _end - _start + 1
                    try:
                        actual_len = segment.stat().st_size
                    except OSError:
                        actual_len = 0
                    if actual_len != expected_len:
                        raise TransferError(
                            f"分段 {index} 大小不一致"
                            f"（期望 {expected_len}，实际 {actual_len}）"
                        )
                    with segment.open("rb") as src:
                        while True:
                            chunk = src.read(1024 * 1024)
                            if not chunk:
                                break
                            out.write(chunk)
                            digest.update(chunk)
                    _remove_quietly(segment)
            hexdigest = digest.hexdigest()
        else:
            hexdigest, _written = _download_single(
                candidates,
                part,
                total,
                cancel_event,
                report,
                attempts=attempts or 0,
                guard=guard,
                timeout=timeout,
                limiter=connection_limiter,
                # 单流只有一条连接，按整文件门槛判定。
                slow_rate=SLOW_RATE_TOTAL,
                switch_on_slow=switch_on_slow,
                patient=patient,
            )

        _check_cancel(cancel_event)
        actual = part.stat().st_size
        if total and actual != total:
            raise TransferError(
                f"文件大小不一致（期望 {total}，实际 {actual}）"
            )
        if sha1 and hexdigest.lower() != sha1.lower():
            raise TransferError("SHA1 校验失败")
        os.replace(part, dest)
        _remove_quietly(_part_meta_path(part))
        if progress_cb is not None:
            progress_cb(actual or total, actual or total)
        net_tune.note_success()
        return actual
    except DownloadCancelled:
        raise
    except Exception as exc:
        # 批量下载里单个文件失败很常见，由 batch 层统一重试；若每个失败
        # 都记进网络档位，导入到一半就可能被误判成弱网把并发压到 1。
        if record_failure:
            net_tune.note_failure()
        if isinstance(exc, TransferError) and "SHA1" in str(exc):
            # 校验失败说明断点数据已损坏，不能继续复用。
            _remove_partial_state(part)
        raise


def download_to_file(
    url: str,
    dest: Path,
    *,
    urls: list[str] | None = None,
    sha1: str = "",
    size: int = 0,
    cancel_event: threading.Event | None = None,
    progress_cb: BytesCallback | None = None,
    connections: int | None = None,
    probe: bool | None = None,
    timeout: float | None = None,
    stall_timeout: float | None = None,
    attempts: int | None = None,
    record_failure: bool = True,
    connection_limiter: threading.BoundedSemaphore | None = None,
    switch_on_slow: bool = False,
    patient: bool = False,
    reuse_cache: bool = True,
) -> int:
    """下载到目标文件，带取消看门狗与长时间无数据保护。

    urls 传入同一文件的镜像线路列表时，分段线程会在各线路之间轮转，
    相当于 PCL2 的「同一文件多下载源」；url 作为断点续传的身份标识
    保持不变。

    attempts 限定每条候选线路的重试次数；调用方在外部按线路逐个尝试
    时传 1，避免同一条死线路被反复重试拖长时间。

    record_failure=False 时失败不计入全局网络档位，供批量下载等会自行
    重试的场景使用，避免个别文件把整体并发降到弱网档位。

    switch_on_slow=True 时，连续两个低速窗口就抛出 RouteTooSlow，
    让外层按候选线路逐个尝试的调用方立刻换线；urls 已包含备用线路
    时保持默认 False，由分段线程自己轮转。

    patient=True 用于外层已无备选线路的最后一条：只放弃完全无数据的
    死线，慢但仍在传输的线路会一直下完，不因滴流反复重连。

    reuse_cache=True 且提供 SHA-1 时，会先查本地内容缓存；同一哈希的
    并发下载通过单飞锁合并，只有第一个任务真正联网，其余任务直接
    从缓存硬链接/复制，避免整合包里重复文件重复下载。
    """
    cancel_event = cancel_event or threading.Event()
    # 首次下载前确认一次网络档位；后续调用直接用缓存结果，不会反复测速。
    net_tune.ensure_profile()
    dest = Path(dest)
    key = str(sha1 or "").strip().lower()
    cache_lock: threading.Lock | None = None
    if reuse_cache and key:
        cache_lock = content_cache.file_lock(key)
        # 等待同哈希任务时保持可取消：另一个任务可能正在下几十 MB 的
        # 文件，用户点取消后这里不能傻等到它结束。
        while not cache_lock.acquire(timeout=0.5):
            _check_cancel(cancel_event)
    try:
        if key:
            # 目标位置已经是正确的文件时直接复用，并顺手补进内容缓存。
            try:
                existing = dest.stat().st_size if dest.is_file() else -1
            except OSError:
                existing = -1
            if existing >= 0 and (not size or existing == int(size)):
                if _sha1_file(dest).lower() == key:
                    content_cache.ingest(dest, key, size=existing)
                    download_telemetry.note_local_reuse(existing)
                    if progress_cb is not None:
                        progress_cb(existing, existing)
                    return existing
            if reuse_cache:
                entry = content_cache.lookup(key, size)
                if entry is not None:
                    try:
                        cached_size = entry.stat().st_size
                    except OSError:
                        cached_size = 0
                    if cached_size and content_cache.materialize(
                        key, dest, cached_size, verify=False
                    ):
                        if progress_cb is not None:
                            progress_cb(cached_size, cached_size)
                        return cached_size
            if reuse_cache and lan_cache.fetch(key, dest, size):
                try:
                    available = dest.stat().st_size
                except OSError:
                    available = int(size or 0)
                if progress_cb is not None:
                    progress_cb(available, available)
                return available

        # 请求的并发先按网络档位收口，再按调度器单文件上限与主机实测
        # 质量调整；没显式传信号量时使用全局共享预算，避免安装器、
        # 整合包和 Mod 下载同时把连接数打满。
        desired = net_tune.connections(6 if connections is None else connections)
        desired = min(desired, scheduler.max_file_connections())
        desired = host_stats.cap_connections(
            [url, *(urls or [])], desired
        )
        connections = max(1, desired)
        if connection_limiter is None:
            connection_limiter = scheduler.limiter()

        guard = _DownloadGuard(
            cancel_event, stall_timeout or net_tune.stall_timeout()
        )
        started = time.monotonic()
        try:
            written = _download_to_file_impl(
                url,
                dest,
                urls=urls,
                sha1=sha1,
                size=size,
                cancel_event=cancel_event,
                progress_cb=progress_cb,
                connections=connections,
                probe=probe,
                timeout=timeout,
                guard=guard,
                attempts=attempts,
                record_failure=record_failure,
                connection_limiter=connection_limiter,
                switch_on_slow=switch_on_slow,
                patient=patient,
            )
        finally:
            guard.stop()
        # 记录实测吞吐：清单测速只能反映延迟，真正下载后才能知道哪条线路快。
        sources.note_throughput(url, written, time.monotonic() - started)
        download_telemetry.note_download_done()
        if key:
            content_cache.ingest(dest, key, size=written)
        return written
    finally:
        if cache_lock is not None:
            cache_lock.release()
            content_cache.release_lock(key, cache_lock)


def download_with_mirrors(
    url: str,
    dest: Path,
    *,
    sha1: str = "",
    size: int = 0,
    cancel_event: threading.Event | None = None,
    progress_cb: BytesCallback | None = None,
    connections: int | None = None,
    stall_timeout: float | None = None,
    verify: Callable[[Path], bool] | None = None,
) -> int:
    """按 mirrors 给出的线路依次尝试下载，线路失败自动切换。

    verify 在整文件下载完成后做内容校验，返回 False 视为该线路失败
    （镜像内容不可信，必须以哈希校验为准）；全部线路失败时抛
    TransferError，并带上最后几条线路的错误原因。
    """
    cancel_event = cancel_event or threading.Event()
    # 已知文件大小时按同档实测吞吐排序，避免小文件快、大文件慢的线路
    # 被优先选中。
    routes = mirrors.candidates(url, prefer_mirror=True, size=size)
    if not routes:
        raise TransferError("没有可用的下载地址")
    errors: list[str] = []
    for route in routes:
        _check_cancel(cancel_event)
        started = time.monotonic()
        try:
            written = download_to_file(
                route,
                dest,
                sha1=sha1,
                size=size,
                cancel_event=cancel_event,
                progress_cb=progress_cb,
                connections=connections,
                stall_timeout=stall_timeout,
            )
        except DownloadCancelled:
            raise
        except Exception as exc:
            mirrors.note_result(route, False)
            errors.append(f"{mirrors.route_label(route)}：{exc}")
            continue
        if verify is not None:
            try:
                passed = bool(verify(dest))
            except DownloadCancelled:
                raise
            except Exception:
                passed = False
            if not passed:
                mirrors.note_result(route, False)
                errors.append(f"{mirrors.route_label(route)}：内容校验失败")
                try:
                    dest.unlink()
                except OSError:
                    pass
                continue
        mirrors.note_result(
            route, True, written, time.monotonic() - started
        )
        return written
    raise TransferError(
        "所有下载线路都失败了（" + "；".join(errors[-4:]) + "）"
    )


@dataclass
class BatchDownload:
    """一个批量下载任务，供整合包等多文件场景使用。"""

    dest: Path
    urls: list[str] | Callable[[], list[str]]
    sha1: str = ""
    size: int = 0
    label: str = ""
    fallback: Callable[[], list[str]] | None = None
    # 为 True 时，urls 里的镜像线路交给下载器内部分段轮转，而不是
    # 一条条串行尝试：切换线路不必整文件重来，断点也能保留。
    parallel_urls: bool = False


def batch_stall_idle() -> float:
    """批量任务里单个文件多久没有新数据就换线路。

    批次内固定 20–25 秒：弱网档位把 stall 抬到 60 秒会让后半段每个
    卡住的文件都多等一倍，限流型卡顿反而应该更快踢掉重来。
    """
    return max(20.0, min(25.0, net_tune.stall_timeout() + 5.0))


def download_batch(
    tasks: list[BatchDownload],
    *,
    cancel_event: threading.Event | None = None,
    connections: int = 4,
    max_workers: int = 8,
    progress_cb: ProgressCallback | None = None,
    percent_range: tuple[int, int] = (0, 100),
    log_cb: LogCallback | None = None,
    label: str = "下载",
    download_func: Callable[..., int] | None = None,
    stall_idle: float | None = None,
    retry_delay: float = 1.5,
    max_retry_tasks: int | None = None,
    connection_budget: int | None = None,
) -> tuple[int, list[str]]:
    """并发下载多个文件，返回 (成功数量, 失败信息)。

    每个任务内部仍可使用多连接分段；多个任务之间共享同一个并发池，
    适合整合包这类包含几十上百个中小文件的场景。不同大小的文件会
    分别给 1/2/8 条分段连接，connection_budget 再用信号量限制整批
    同时在跑的连接总数，避免大文件一多就把出口打爆。

    未显式给 connection_budget 时使用启动器全局调度器的共享连接池，
    与安装器、Mod 下载共用同一份预算；同一 SHA-1 的文件会先查本地
    内容缓存，命中后直接硬链接/复制，不再联网。

    首轮结束后，少量失败的任务会自动再试一轮（默认不超过总数的
    四分之一，且至少放开 2 个；retry_delay 可调，测试传 0）。失败数
    太多时通常说明网络整体不可用，直接返回失败信息，避免把等待时间
    翻倍。
    """
    cancel_event = cancel_event or threading.Event()
    task_list = list(tasks)
    if not task_list:
        return 0, []
    # 大文件优先提交：整合包这类几十上百个文件的场景里，最大的文件如果
    # 排在队尾，其他文件都下完了它才刚开始，进度条会长时间卡在最后一段。
    # 未知大小的任务保持原相对顺序，排在已知大小之后。
    task_list.sort(key=lambda task: -(int(task.size or 0)))
    net_tune.ensure_profile()
    connections = net_tune.connections(connections)
    max_workers = net_tune.workers(max_workers)
    max_workers = scheduler.worker_limit(max_workers)
    max_workers = max(1, min(max_workers, scheduler.task_budget()))
    if connection_budget is None:
        # 全局共享预算：批量下载不再单独造一个信号量，否则同时开两个
        # 整合包导入时仍会各拿一份预算，总连接数照样翻倍。
        limiter = scheduler.limiter()
    else:
        limiter = (
            threading.BoundedSemaphore(max(1, int(connection_budget)))
            if connection_budget
            else None
        )
    if stall_idle is None:
        stall_idle = batch_stall_idle()

    started_at = time.time()
    start_pct, end_pct = percent_range
    total_bytes = sum(max(0, int(task.size or 0)) for task in task_list)
    total_tasks = len(task_list)
    lock = threading.Lock()
    per_task_done: dict[int, int] = {}
    state = {
        "bytes": 0,
        "tasks": 0,
        "last_report": 0.0,
        "last_activity": time.time(),
        "max_percent": start_pct,
        "slow_note": "",
        "cache_hits": 0,
        "lan_hits": 0,
        "retries": 0,
        # 短窗口速率，收尾阶段显示“当前 xx KB/s”。只是提示，不参与
        # 任何调度；用指数滑动平均避免界面数字来回跳。
        "rate": 0.0,
        "rate_bytes": 0,
        "rate_time": time.time(),
    }
    # 以任务下标为键：重试成功时可以直接移除，不会重复计数。
    failures: dict[int, str] = {}

    def percent_for(fraction: float) -> int:
        fraction = max(0.0, min(1.0, fraction))
        return int(start_pct + (end_pct - start_pct) * fraction)

    def emit(force: bool = False) -> None:
        with lock:
            fraction = (
                min(1.0, state["bytes"] / total_bytes)
                if total_bytes
                else state["tasks"] / max(1, total_tasks)
            )
            percent = max(state["max_percent"], percent_for(fraction))
            state["max_percent"] = percent
            now = time.time()
            if not force and now - state["last_report"] < 0.15:
                return
            state["last_report"] = now
            done_bytes = state["bytes"]
            done_tasks = state["tasks"]
            note = state["slow_note"]
            rate_elapsed = now - state["rate_time"]
            if rate_elapsed >= 0.5:
                delta = max(0, done_bytes - state["rate_bytes"])
                instant = delta / rate_elapsed
                previous = state["rate"]
                state["rate"] = (
                    instant if previous <= 0 else previous * 0.4 + instant * 0.6
                )
                state["rate_bytes"] = done_bytes
                state["rate_time"] = now
            rate = state["rate"]
        if progress_cb is None:
            return
        remaining_tasks = total_tasks - done_tasks
        if 0 < remaining_tasks <= 2:
            # 收尾阶段不再显示“42/43”，改为用户真正关心的信息：
            # 还剩几个文件、多大、现在跑多快。尾文件卡住时能一眼看出
            # 是在慢慢传还是完全没数据。
            message = f"{label} 剩余 {remaining_tasks} 个文件"
            if total_bytes:
                remaining_bytes = max(0, total_bytes - done_bytes)
                message += f" {remaining_bytes / 1024 / 1024:.1f} MB"
            if rate > 0:
                if rate >= 1024 * 1024:
                    message += f" · 当前 {rate / 1024 / 1024:.1f} MB/s"
                else:
                    message += f" · 当前 {rate / 1024:.0f} KB/s"
            progress_cb(percent, message + note)
            return
        message = f"{label} {done_tasks}/{total_tasks}"
        if total_bytes:
            message += (
                f" · {done_bytes / 1024 / 1024:.1f}"
                f"/{total_bytes / 1024 / 1024:.1f} MB"
            )
        progress_cb(percent, message + note)

    def report_file(index: int, done: int) -> None:
        with lock:
            previous = per_task_done.get(index, 0)
            delta = done - previous if done >= previous else done
            per_task_done[index] = done
            state["bytes"] += max(0, delta)
            if delta > 0:
                state["last_activity"] = time.time()
        emit()

    def reset_file(index: int) -> None:
        """换下载地址重试时扣掉上一次已经上报的字节，避免进度虚高。"""
        with lock:
            previous = per_task_done.pop(index, 0)
            state["bytes"] -= previous

    def task_connections(task: BatchDownload, tail: bool = False) -> int:
        """按文件大小给分段连接：小文件单流，大文件才多连接。

        tail 为 True 时批次里只剩一两个文件，其它连接早已空闲，
        给 >8 MiB 的尾文件临时翻倍分段，避免最后一条连接拖尾。
        """
        size = max(0, int(task.size or 0))
        if size and size < 1024 * 1024:
            return 1
        if size and size < 8 * 1024 * 1024:
            return min(2, connections)
        if size and size < 32 * 1024 * 1024:
            count = min(8, connections)
        else:
            count = connections
        if tail and connections >= 2:
            count = max(count, min(8, int(connections) * 2))
        return count

    def attempt(
        url: str,
        task: BatchDownload,
        index: int,
        extra_urls: list[str] | None = None,
        patient: bool = False,
    ) -> bool:
        local_cancel = threading.Event()
        stop_watch = threading.Event()
        last_data = [time.monotonic()]
        func = download_func or download_to_file
        # 内置下载器自己带 socket 超时和 stall 看门狗，批次看门狗只是
        # “整条链路真的不动了”的最后防线。窗口必须覆盖一次 16 KiB
        # 读块在滴流线路上的耗时，否则 0.6 KB/s 级别的连接会在读到
        # 一半时被批次层取消。自定义下载函数没有这层保护，仍按
        # stall_idle 兜底。
        watch_idle = float(stall_idle)
        if func is download_to_file:
            watch_idle = max(watch_idle, net_tune.stall_timeout() + 30.0)

        def on_bytes(done: int, _total: int) -> None:
            last_data[0] = time.monotonic()
            report_file(index, max(0, int(done)))

        def watch() -> None:
            while not stop_watch.wait(0.5):
                if cancel_event.is_set():
                    local_cancel.set()
                    return
                if time.monotonic() - last_data[0] >= watch_idle:
                    local_cancel.set()
                    return

        watcher = threading.Thread(
            target=watch, name="dkl-batch-stall", daemon=True
        )
        watcher.start()
        extra: dict[str, object] = {}
        if func is download_to_file:
            # 批量层会自行重试，失败不再计入全局网络档位，避免导入到
            # 一半时被个别文件误判成弱网。
            extra["record_failure"] = False
            extra["patient"] = bool(patient)
            if limiter is not None:
                extra["connection_limiter"] = limiter
            if extra_urls:
                extra["urls"] = extra_urls
        with lock:
            tail = total_tasks - state["tasks"] <= 2
        try:
            func(
                url,
                task.dest,
                sha1=task.sha1,
                size=task.size,
                cancel_event=local_cancel,
                progress_cb=on_bytes,
                connections=task_connections(task, tail),
                **extra,
            )
        except DownloadCancelled:
            if cancel_event.is_set():
                raise
            raise TransferError(
                f"连续 {watch_idle:.0f} 秒没有新数据，已切换线路"
            )
        finally:
            stop_watch.set()
        return True

    @contextlib.contextmanager
    def task_slot():
        """占用一个全局任务名额，多个批次同时运行时也不会叠加。

        以前只有统计接口会访问 task_limiter，实际下载工作从未申请名额，
        两个整合包同时导入时任务数直接翻倍，下载中心显示的占用也一直是
        0。这里按文件占用、结束归还，缩容时新任务等待，旧任务自然退出。
        """
        limiter = scheduler.task_limiter()
        while True:
            if cancel_event.is_set():
                raise DownloadCancelled()
            if limiter.acquire(timeout=0.25):
                break
        try:
            yield
        finally:
            limiter.release()

    def run_task(index: int, task: BatchDownload) -> bool:
        with task_slot():
            return _run_task(index, task)

    def _run_task(index: int, task: BatchDownload) -> bool:
        if cancel_event.is_set():
            raise DownloadCancelled()
        task.dest = Path(task.dest)
        errors: list[str] = []
        try:
            task.dest.parent.mkdir(parents=True, exist_ok=True)
            if task.sha1 and content_cache.enabled():
                # 整合包里同一个依赖库常出现在多个版本/多个包中，缓存命中
                # 就不必等网络，也不必占着一个下载 worker 去等单飞锁。
                cached_ok = content_cache.materialize(
                    task.sha1, task.dest, int(task.size or 0)
                )
                if cached_ok:
                    cached_size = int(task.size or 0)
                    if not cached_size:
                        try:
                            cached_size = task.dest.stat().st_size
                        except OSError:
                            cached_size = 0
                    report_file(index, cached_size)
                    with lock:
                        state["tasks"] += 1
                        state["cache_hits"] += 1
                    if log_cb is not None:
                        log_cb(f"复用本地缓存：{task.label or task.dest.name}")
                    net_tune.note_success()
                    emit(force=True)
                    return True
            if task.sha1 and lan_cache.fetch(
                task.sha1, task.dest, int(task.size or 0)
            ):
                lan_size = int(task.size or 0)
                if not lan_size:
                    try:
                        lan_size = task.dest.stat().st_size
                    except OSError:
                        lan_size = 0
                report_file(index, lan_size)
                with lock:
                    state["tasks"] += 1
                    state["lan_hits"] += 1
                if log_cb is not None:
                    log_cb(f"复用局域网缓存：{task.label or task.dest.name}")
                net_tune.note_success()
                emit(force=True)
                return True
            raw_urls = task.urls() if callable(task.urls) else task.urls
        except DownloadCancelled:
            raise
        except Exception as exc:
            errors.append(str(exc))
            raw_urls = []
        candidates: list[str] = []
        seen: set[str] = set()
        for url in raw_urls or []:
            if url and url not in seen:
                seen.add(url)
                candidates.append(url)

        succeeded = False
        if task.parallel_urls and len(candidates) > 1:
            # 同一文件的镜像线路交给下载器内部分段轮转：主 URL 作为
            # 断点身份保持不变，切换线路时已下载的分段不会作废。
            # 批次看门狗只说明“这次连接卡住了”，不代表线路不可用；
            # 同一个线路列表再续传一次，20 秒抖动不会直接毁掉整个导入。
            for retry_index in range(2):
                if retry_index:
                    with lock:
                        state["retries"] += 1
                    download_telemetry.note_retry()
                try:
                    attempt(
                        candidates[0], task, index, extra_urls=candidates[1:]
                    )
                    succeeded = True
                    break
                except DownloadCancelled:
                    raise
                except Exception as exc:
                    errors.append(str(exc))
                    if cancel_event.is_set():
                        raise
                    if retry_index == 0:
                        reset_file(index)
                        time.sleep(0.3)
        else:
            for position, url in enumerate(candidates):
                if cancel_event.is_set():
                    raise DownloadCancelled()
                if position:
                    reset_file(index)
                # 最后一条候选且没有后续回退时才用 patient：滴流线路
                # 换无可换，慢也比整文件判失败强；前面还有备选线路时
                # 仍让低速早断尽快换线。
                patient = position == len(candidates) - 1 and task.fallback is None
                try:
                    attempt(url, task, index, patient=patient)
                    succeeded = True
                    break
                except DownloadCancelled:
                    raise
                except Exception as exc:
                    errors.append(str(exc))

        if not succeeded and task.fallback is not None:
            try:
                fallback_urls = task.fallback() or []
            except Exception:
                fallback_urls = []
            for url in fallback_urls:
                if not url or url in seen:
                    continue
                seen.add(url)
                if cancel_event.is_set():
                    raise DownloadCancelled()
                reset_file(index)
                # 回退线路是最后手段，滴流也让它跑完。
                try:
                    attempt(url, task, index, patient=True)
                    succeeded = True
                    break
                except DownloadCancelled:
                    raise
                except Exception as exc:
                    errors.append(str(exc))

        if succeeded:
            if task.size:
                report_file(index, int(task.size))
            with lock:
                state["tasks"] += 1
            if log_cb is not None:
                log_cb(f"下载完成：{task.label or task.dest.name}")
            # 成功也按文件计入窗口：一批文件里只有个别失败时，整体
            # 成功率仍然很高，不该让失败样本在窗口里越积越多。
            net_tune.note_success()
            emit(force=True)
            return True

        with lock:
            failures[index] = (
                f"{task.label or task.dest.name}："
                f"{errors[-1] if errors else '没有可用的下载地址'}"
            )
            state["tasks"] += 1
        # 一个文件的多条候选已在 attempt 里试完，这里只记一次失败；
        # 档位窗口按文件而不是候选计数，单个坏文件不会独自压垮并发。
        net_tune.note_failure()
        emit(force=True)
        return False

    successes = 0
    workers = max(1, min(int(max_workers), len(task_list)))

    # 进度心跳：所有连接都卡住时进度条本来不会有任何变化，看起来就像
    # 「卡死」。这里定期更新提示文字，告诉用户仍在自动重试。
    monitor_stop = threading.Event()

    def heartbeat() -> None:
        last_note = 0.0
        last_log = 0.0
        while not monitor_stop.wait(3.0):
            now = time.time()
            with lock:
                idle = now - state["last_activity"]
                if idle < 10.0:
                    if not state["slow_note"]:
                        continue
                    state["slow_note"] = ""
                    force = True
                else:
                    if now - last_note < 15.0:
                        continue
                    last_note = now
                    state["slow_note"] = " · 网络较慢，正在自动重试…"
                    force = True
                    should_log = log_cb is not None and now - last_log >= 30.0
                    if should_log:
                        last_log = now
                        done_bytes = state["bytes"]
                        done_tasks = state["tasks"]
            emit(force=force)
            if idle >= 10.0 and should_log:
                log_cb(
                    f"{label}：已 {int(idle)} 秒没有新数据，"
                    f"已完成 {done_tasks}/{total_tasks} 个文件，"
                    f"{done_bytes / 1024 / 1024:.1f} MB，正在自动重试"
                )

    monitor = threading.Thread(
        target=heartbeat, name="dkl-batch-heartbeat", daemon=True
    )
    monitor.start()
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(run_task, index, task)
                for index, task in enumerate(task_list)
            ]
            try:
                for future in as_completed(futures):
                    if future.result():
                        successes += 1
            except DownloadCancelled:
                for future in futures:
                    future.cancel()
                raise

            # 首轮失败往往只是线路瞬时抖动。失败文件很少时统一再试
            # 一轮，用户不必为几个文件重跑整个导入；失败太多说明网络
            # 整体不可用，此时重试只会把等待时间翻倍。
            retry_limit = (
                max(2, total_tasks // 4)
                if max_retry_tasks is None
                else max(0, int(max_retry_tasks))
            )
            retry_indexes = sorted(failures)
            if (
                retry_indexes
                and len(retry_indexes) <= retry_limit
                and not cancel_event.is_set()
            ):
                with lock:
                    for index in retry_indexes:
                        failures.pop(index, None)
                    state["tasks"] = max(
                        0, state["tasks"] - len(retry_indexes)
                    )
                if log_cb is not None:
                    log_cb(
                        f"{label}：{len(retry_indexes)} 个文件失败，"
                        "正在自动重试…"
                    )
                emit(force=True)
                if retry_delay > 0:
                    time.sleep(min(10.0, float(retry_delay)))
                for index in retry_indexes:
                    if cancel_event.is_set():
                        raise DownloadCancelled()
                    with lock:
                        state["retries"] += 1
                    download_telemetry.note_retry()
                    reset_file(index)
                    if run_task(index, task_list[index]):
                        successes += 1
    finally:
        monitor_stop.set()
        with lock:
            state["slow_note"] = ""

    with lock:
        cache_hits = int(state["cache_hits"])
        lan_hits = int(state.get("lan_hits") or 0)
        retries = int(state.get("retries") or 0)
        handled_bytes = int(state.get("bytes") or 0)
    if cache_hits and log_cb is not None:
        log_cb(f"{label}：{cache_hits} 个文件直接复用本地缓存，未联网")
    if lan_hits and log_cb is not None:
        log_cb(f"{label}：{lan_hits} 个文件来自局域网缓存，未走互联网")
    if log_cb is not None:
        parts = [f"耗时 {format_duration(time.time() - started_at)}"]
        parts.append(f"文件 {successes + len(failures)} 个")
        if handled_bytes:
            parts.append(f"处理 {handled_bytes / 1024 / 1024:.1f} MB")
        if retries:
            parts.append(f"重试 {retries} 次")
        if cache_hits:
            parts.append(f"缓存命中 {cache_hits} 个")
        if lan_hits:
            parts.append(f"局域网命中 {lan_hits} 个")
        log_cb(f"{label}：" + " · ".join(parts))
    return successes, list(failures.values())


def _looks_like_partial(path: Path) -> bool:
    name = path.name.lower()
    return ".part" in name and (
        name.endswith(".part")
        or name.endswith(".part.part")
        or ".part.seg" in name
        or name.endswith(".part.tmp")
        or name.endswith(".part.json")
        or name.endswith(".part.json.tmp")
    )


def partial_files(root: Path) -> list[Path]:
    root = Path(root)
    result: list[Path] = []
    if not root.exists():
        return result
    try:
        for path in root.rglob("*"):
            if path.is_file() and _looks_like_partial(path):
                result.append(path)
    except OSError:
        return result
    return result


def cleanup_partial_files(root: Path) -> tuple[int, int]:
    """删除 root 下所有下载临时文件，返回 (数量, 字节数)。"""
    removed = 0
    freed = 0
    for path in partial_files(Path(root)):
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        try:
            path.unlink()
        except OSError:
            continue
        removed += 1
        freed += size
    return removed, freed
