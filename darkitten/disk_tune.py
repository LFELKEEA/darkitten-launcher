"""按磁盘实测吞吐调整并发，并在写入前估算可用空间。

启动器里真正吃磁盘的环节是解压、哈希校验和整合包导出。仅凭磁盘名称
（HDD / SATA SSD / NVMe）判断并不可靠：USB 硬盘盒、虚拟机和移动固态
都会让同一类磁盘差出几倍。这里用一次 4 MiB 顺序写 + 读回实测吞吐，
失败时回退到不限制，绝不因为探测失败阻断任务。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

_PROBE_BYTES = 4 * 1024 * 1024
_PROBE_BLOCK = 1024 * 1024
_PROBE_TTL = 900.0
_PROBE_MIN_FREE = 64 * 1024 * 1024
_DISK_CACHE: dict[str, tuple[float, "DiskProbe"]] = {}
_KIND_CACHE: dict[str, tuple[float, str]] = {}
_cache_lock = threading.Lock()

ProbeFunc = Callable[[Path], "DiskProbe"]


class DiskSpaceError(OSError):
    """目标磁盘空间不足，提前终止而不是写到一半失败。"""


@dataclass(frozen=True)
class DiskProbe:
    write_mbps: float = 0.0
    read_mbps: float = 0.0

    @property
    def usable(self) -> bool:
        return self.write_mbps > 0 or self.read_mbps > 0


@dataclass(frozen=True)
class DiskSpace:
    free: int | None
    needed: int
    required: int
    ok: bool

    @property
    def message(self) -> str:
        if self.ok or self.free is None:
            return ""
        return (
            f"磁盘空间不足：需要约 {human_bytes(self.required)}，"
            f"目标磁盘只剩 {human_bytes(self.free)}。"
            "请清理空间或换到空间更大的磁盘后重试。"
        )


def human_bytes(value: int | float) -> str:
    size = max(0.0, float(value or 0))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def volume_key(path: Path | str) -> str:
    target = Path(path)
    try:
        return (str(target.resolve().anchor) or str(target.anchor)).lower()
    except OSError:
        return str(target.anchor).lower()


def existing_dir(directory: Path | str) -> Path | None:
    """向上找到第一个存在的目录；目标盘还没建目录时也能探测。"""
    current = Path(directory)
    for _ in range(12):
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


def free_bytes(directory: Path | str) -> int | None:
    target = existing_dir(directory)
    if target is None:
        return None
    try:
        return int(shutil.disk_usage(str(target)).free)
    except OSError:
        return None


def check_space(
    directory: Path | str,
    needed: int,
    *,
    headroom: float = 0.02,
    minimum_headroom: int = 16 * 1024 * 1024,
) -> DiskSpace:
    """估算写入 ``needed`` 字节是否放得下；无法读取时按放得下处理。"""
    try:
        size = max(0, int(needed or 0))
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        return DiskSpace(None, 0, 0, True)
    overhead = max(int(minimum_headroom), int(size * max(0.0, headroom)))
    required = size + overhead
    free = free_bytes(directory)
    if free is None:
        return DiskSpace(None, size, required, True)
    return DiskSpace(free, size, required, free >= required)


def require_space(directory: Path | str, needed: int, label: str = "写入") -> None:
    report = check_space(directory, needed)
    if not report.ok:
        prefix = f"{label}失败：" if label else ""
        raise DiskSpaceError(prefix + report.message)


def _network_path(path: Path) -> bool:
    text = str(path)
    return text.startswith("\\\\") or text.startswith("//")


def probe(directory: Path | str) -> DiskProbe:
    """实测目录所在磁盘的写/读吞吐（MB/s），带 15 分钟缓存。"""
    target = existing_dir(directory)
    if target is None or _network_path(target):
        return DiskProbe()
    key = volume_key(target)
    now = time.monotonic()
    with _cache_lock:
        cached = _DISK_CACHE.get(key)
        if cached is not None and now - cached[0] < _PROBE_TTL:
            return cached[1]
    free = free_bytes(target)
    if free is not None and free < _PROBE_MIN_FREE:
        return DiskProbe()
    handle = None
    probe_path: Path | None = None
    write_mbps = 0.0
    read_mbps = 0.0
    try:
        fd, name = tempfile.mkstemp(
            prefix=".dkl-disk-probe-", suffix=".tmp", dir=str(target)
        )
        probe_path = Path(name)
        handle = os.fdopen(fd, "w+b")
        block = b"\0" * _PROBE_BLOCK
        started = time.perf_counter()
        remaining = _PROBE_BYTES
        while remaining > 0:
            chunk = block if remaining >= len(block) else block[:remaining]
            handle.write(chunk)
            remaining -= len(chunk)
        handle.flush()
        os.fsync(handle.fileno())
        write_elapsed = max(0.001, time.perf_counter() - started)
        write_mbps = _PROBE_BYTES / write_elapsed / 1024 / 1024
        handle.seek(0)
        started = time.perf_counter()
        remaining = _PROBE_BYTES
        while remaining > 0:
            chunk = handle.read(min(_PROBE_BLOCK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
        read_elapsed = max(0.001, time.perf_counter() - started)
        read_mbps = (_PROBE_BYTES - remaining) / read_elapsed / 1024 / 1024
    except OSError:
        pass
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
    result = DiskProbe(write_mbps, read_mbps)
    if result.usable:
        with _cache_lock:
            _DISK_CACHE[key] = (time.monotonic(), result)
    return result


def _probe_value(
    directory: Path | str, probe_func: ProbeFunc | None
) -> DiskProbe:
    try:
        if probe_func is not None:
            value = probe_func(Path(directory))
            if isinstance(value, DiskProbe):
                return value
            speed = float(value)
            return DiskProbe(speed, speed) if speed > 0 else DiskProbe()
        return probe(directory)
    except Exception:
        return DiskProbe()


def _cap_by_read_speed(read_mbps: float, requested: int) -> int:
    if read_mbps <= 0:
        return requested
    if read_mbps < 40:
        return min(requested, 1)
    if read_mbps < 120:
        return min(requested, 2)
    if read_mbps < 300:
        return min(requested, 4)
    if read_mbps < 800:
        return min(requested, 6)
    return min(requested, 8)


def plan_hash_workers(
    directory: Path | str,
    requested: int,
    *,
    files: int = 0,
    total_bytes: int = 0,
    probe_func: ProbeFunc | None = None,
) -> int:
    """按磁盘实测读速限制并行哈希/校验线程。

    小批量直接按请求值执行，避免为了几个文件做 4 MiB 探测。机械盘和
    慢速 USB 盘会被压到 1-2 线程，NVMe 才允许 8 线程。
    """
    try:
        count = max(1, int(requested or 1))
    except (TypeError, ValueError):
        count = 1
    count = min(count, 16)
    if count <= 1:
        return count
    try:
        size = max(0, int(total_bytes or 0))
        amount = max(0, int(files or 0))
    except (TypeError, ValueError):
        size = 0
        amount = 0
    if amount and amount < 8:
        return min(count, 4)
    if size and size < 8 * 1024 * 1024:
        return min(count, 4)
    if not amount and not size:
        return count
    if amount < 64 and size < 64 * 1024 * 1024:
        # 几十个文件不值得先花一秒做磁盘探测，直接按中等并发执行。
        return min(count, 4)
    speed = _probe_value(directory, probe_func).read_mbps
    return max(1, _cap_by_read_speed(speed, count))


def plan_meta_workers(
    directory: Path | str,
    requested: int,
    *,
    files: int = 0,
    probe_func: ProbeFunc | None = None,
) -> int:
    """按磁盘读速限制大量 stat / 小文件检查的线程数。"""
    try:
        count = max(1, int(requested or 1))
    except (TypeError, ValueError):
        count = 1
    count = min(count, 16)
    if count <= 1:
        return count
    if files and files < 64:
        return min(count, 4)
    if not files:
        return count
    speed = _probe_value(directory, probe_func).read_mbps
    if speed <= 0:
        return count
    # 元数据随机读比顺序读更吃亏，机械盘再收紧一档。
    if speed < 120:
        return min(count, 2)
    if speed < 400:
        return min(count, 4)
    if speed < 1200:
        return min(count, 6)
    return min(count, 8)


def disk_kind(directory: Path | str) -> str:
    """读取物理磁盘类型用于展示；失败返回“未知磁盘”。"""
    if sys.platform != "win32":
        return "未知磁盘"
    target = existing_dir(directory)
    if target is None or _network_path(target):
        return "未知磁盘"
    drive = volume_key(target).rstrip("\\/:")
    if len(drive) != 1 or not drive.isalpha():
        return "未知磁盘"
    now = time.monotonic()
    with _cache_lock:
        cached = _KIND_CACHE.get(drive)
        if cached is not None and now - cached[0] < 3600:
            return cached[1]
    script = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
        f"$p=Get-Partition -DriveLetter '{drive}' -ErrorAction Stop | "
        "Select-Object -First 1;"
        "$d=$p | Get-Disk;"
        "[pscustomobject]@{MediaType=[string]$d.MediaType;"
        "BusType=[string]$d.BusType}|ConvertTo-Json -Compress"
    )
    label = "未知磁盘"
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=flags,
        )
        if completed.returncode == 0 and completed.stdout.strip():
            data = json.loads(completed.stdout.strip())
            bus = str(data.get("BusType") or "")
            media = str(data.get("MediaType") or "")
            if "NVMe" in bus:
                label = "NVMe SSD"
            elif "USB" in bus:
                label = "USB 存储"
            elif media.upper() == "SSD":
                label = "SATA SSD"
            elif media.upper() == "HDD":
                label = "机械硬盘"
    except Exception:
        label = "未知磁盘"
    with _cache_lock:
        _KIND_CACHE[drive] = (time.monotonic(), label)
    return label


def describe(directory: Path | str, probe_func: ProbeFunc | None = None) -> str:
    """一行磁盘信息，写进阶段日志。"""
    kind = disk_kind(directory)
    speed = _probe_value(directory, probe_func)
    parts = [kind]
    if speed.read_mbps > 0:
        parts.append(f"读 {speed.read_mbps:.0f} MB/s")
    if speed.write_mbps > 0:
        parts.append(f"写 {speed.write_mbps:.0f} MB/s")
    return " · ".join(parts)
