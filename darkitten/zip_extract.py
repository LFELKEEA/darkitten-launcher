from __future__ import annotations

import os
import queue
import shutil
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

# 解压是磁盘密集型任务，实测 4 线程在机械盘和 SSD 上都最稳。
DEFAULT_EXTRACT_THREADS = 4
_SMALL_BUFFER = 1024 * 1024
_LARGE_BUFFER = 4 * 1024 * 1024
_LARGE_FILE = 8 * 1024 * 1024

# 慢盘上多线程解压只会互相抢磁头。导入大包前用 4 MiB 顺序写 + fsync
# 实测一次落盘速度，按结果压线程数；同一块盘 15 分钟内复用结果。
_DISK_PROBE_BYTES = 4 * 1024 * 1024
_DISK_PROBE_BLOCK = 1024 * 1024
_DISK_PROBE_TTL = 900.0
_DISK_PROBE_MIN_TOTAL = 8 * 1024 * 1024
_DISK_PROBE_MIN_FILES = 24
_DISK_CAPS: tuple[tuple[float, int], ...] = (
    (8.0, 1),
    (25.0, 2),
    (70.0, 3),
    (150.0, 4),
    (float("inf"), 6),
)
_DISK_CACHE: dict[str, tuple[float, float]] = {}
_probe_lock = threading.Lock()


class ZipExtractError(Exception):
    pass


class ZipExtractCancelled(ZipExtractError):
    pass


@dataclass(frozen=True)
class ExtractJob:
    info: zipfile.ZipInfo
    destination: Path
    label: str = ""
    # 全新版本目录里的目标文件必然不存在，可省掉每个文件一次 exists() 系统调用。
    check_exists: bool = True


@dataclass
class ExtractStats:
    added: int = 0
    skipped: int = 0
    bytes_written: int = 0


ProgressCallback = Callable[[int, int, str], None]


def _volume_key(directory: Path) -> str:
    try:
        return (str(directory.resolve().anchor) or str(directory.anchor)).lower()
    except OSError:
        return str(directory.anchor).lower()


def _existing_dir(directory: Path) -> Path | None:
    current = directory
    for _ in range(10):
        try:
            if current.is_dir():
                return current
        except OSError:
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent
    return None


def disk_write_mbps(directory: Path | str) -> float:
    """实测目录所在磁盘的顺序写速度（MB/s），失败返回 0 表示不调整。"""
    target = _existing_dir(Path(directory))
    if target is None:
        return 0.0
    key = _volume_key(target)
    now = time.monotonic()
    with _probe_lock:
        cached = _DISK_CACHE.get(key)
        if cached is not None and now - cached[0] < _DISK_PROBE_TTL:
            return cached[1]
        handle = None
        probe_path: Path | None = None
        try:
            fd, name = tempfile.mkstemp(
                prefix=".dkl-io-probe-", suffix=".tmp", dir=str(target)
            )
            probe_path = Path(name)
            handle = os.fdopen(fd, "wb")
            block = b"\0" * _DISK_PROBE_BLOCK
            started = time.perf_counter()
            remaining = _DISK_PROBE_BYTES
            while remaining > 0:
                chunk = block if remaining >= len(block) else block[:remaining]
                handle.write(chunk)
                remaining -= len(chunk)
            handle.flush()
            os.fsync(handle.fileno())
            elapsed = max(0.001, time.perf_counter() - started)
            mbps = _DISK_PROBE_BYTES / elapsed / 1024 / 1024
        except OSError:
            mbps = 0.0
        finally:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
            if probe_path is not None:
                try:
                    probe_path.unlink(missing_ok=True)
                except OSError:
                    pass
        if mbps > 0:
            _DISK_CACHE[key] = (time.monotonic(), mbps)
        return mbps


def plan_extract_threads(
    jobs: list[ExtractJob],
    requested: int = DEFAULT_EXTRACT_THREADS,
    probe: Callable[[Path], float] | None = None,
) -> int:
    """结合文件规模与目标磁盘写速决定解压线程数。"""
    if not jobs:
        return 1
    try:
        count = max(1, int(requested or DEFAULT_EXTRACT_THREADS))
    except (TypeError, ValueError):
        count = DEFAULT_EXTRACT_THREADS
    total_size = sum(max(0, int(job.info.file_size)) for job in jobs)
    average_size = total_size / len(jobs)
    if count > 2 and average_size < 64 * 1024:
        # 大量几 KB 的小文件受文件系统元数据限制，2 线程反而比 4/8 线程快。
        count = 2
    if (
        count > 1
        and total_size >= _DISK_PROBE_MIN_TOTAL
        and len(jobs) >= _DISK_PROBE_MIN_FILES
    ):
        directory = jobs[0].destination.parent
        try:
            mbps = float(probe(directory) if probe is not None else disk_write_mbps(directory))
        except Exception:
            mbps = 0.0
        if mbps > 0:
            for threshold, cap in _DISK_CAPS:
                if mbps < threshold:
                    count = min(count, cap)
                    break
    return max(1, min(count, len(jobs)))


def extract_zip_entries(
    zip_path: Path | str,
    jobs: list[ExtractJob],
    *,
    threads: int = DEFAULT_EXTRACT_THREADS,
    overwrite: bool = False,
    cancel_event: threading.Event | None = None,
    progress_cb: ProgressCallback | None = None,
    progress_interval: float = 0.08,
) -> ExtractStats:
    """并行解压已经规划好目标路径的 ZIP 条目。

    progress_cb 参数为 (已处理字节, 已处理文件数, 最近文件标签)，默认按时间节流，
    避免几万个小文件产生同样数量的跨线程 UI 信号。
    """
    stats = ExtractStats()
    if not jobs:
        return stats
    archive = Path(zip_path)
    external_cancel = cancel_event or threading.Event()
    stop = threading.Event()
    lock = threading.Lock()
    pending: queue.SimpleQueue[ExtractJob] = queue.SimpleQueue()
    for job in jobs:
        pending.put(job)

    done_bytes = 0
    done_files = 0
    last_report = 0.0
    first_error: BaseException | None = None

    def report(label: str) -> None:
        nonlocal last_report
        if progress_cb is None:
            return
        now = time.monotonic()
        with lock:
            if now - last_report < progress_interval:
                return
            last_report = now
            snapshot = (done_bytes, done_files)
        progress_cb(snapshot[0], snapshot[1], label)

    def worker() -> None:
        nonlocal done_bytes, done_files, first_error
        buffer = _SMALL_BUFFER
        created_dirs: set[Path] = set()
        try:
            with zipfile.ZipFile(archive) as zf:
                while not stop.is_set() and not external_cancel.is_set():
                    try:
                        job = pending.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        size = max(0, int(job.info.file_size))
                        if (
                            job.check_exists
                            and not overwrite
                            and job.destination.exists()
                        ):
                            with lock:
                                stats.skipped += 1
                                done_bytes += size
                                done_files += 1
                            report(job.label)
                            continue
                        parent = job.destination.parent
                        if parent not in created_dirs:
                            parent.mkdir(parents=True, exist_ok=True)
                            created_dirs.add(parent)
                        buffer = _LARGE_BUFFER if size >= _LARGE_FILE else _SMALL_BUFFER
                        with zf.open(
                            zf.getinfo(job.info.filename)
                        ) as src, job.destination.open("wb") as out:
                            shutil.copyfileobj(src, out, buffer)
                        with lock:
                            stats.added += 1
                            stats.bytes_written += size
                            done_bytes += size
                            done_files += 1
                        report(job.label)
                    except Exception as exc:
                        with lock:
                            if first_error is None:
                                first_error = ZipExtractError(
                                    f"{job.label or job.info.filename}：{exc}"
                                )
                        stop.set()
                        break
        except Exception as exc:
            with lock:
                if first_error is None:
                    first_error = ZipExtractError(str(exc))
            stop.set()

    count = plan_extract_threads(jobs, threads)
    threads_list = [
        threading.Thread(target=worker, name=f"dkl-extract-{i}", daemon=True)
        for i in range(count)
    ]
    for thread in threads_list:
        thread.start()
    for thread in threads_list:
        thread.join()

    if external_cancel.is_set():
        raise ZipExtractCancelled("导入已取消")
    if first_error is not None:
        raise ZipExtractError(str(first_error)) from first_error
    if progress_cb is not None:
        with lock:
            snapshot = (done_bytes, done_files)
        progress_cb(snapshot[0], snapshot[1], "")
    return stats
