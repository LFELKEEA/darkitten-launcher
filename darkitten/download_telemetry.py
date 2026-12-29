"""本次运行的下载与缓存统计。

缓存命中、局域网复用和实际联网下载分散在下载器、内容缓存、整合包导入
等多条路径上，界面此前只能看到单个任务的进度。这里用一组线程安全的
累加器记录启动器本次运行（进程启动至今）的流量与复用，供下载中心和
设置页展示。

只统计字节数与命中次数，不保存 URL、文件名或账号信息，也不写盘；
重启启动器后从零开始。
"""

from __future__ import annotations

import threading
import time

_lock = threading.Lock()
_started = time.time()
_download_bytes = 0
_download_files = 0
_cache_bytes = 0
_cache_hits = 0
_lan_bytes = 0
_lan_hits = 0
_local_bytes = 0
_local_hits = 0
_retries = 0


def note_download(count: int) -> None:
    """记录实际从网络收到的字节（含断点续传与重试的流量）。"""
    value = int(count or 0)
    if value <= 0:
        return
    global _download_bytes
    with _lock:
        _download_bytes += value


def note_download_done() -> None:
    """一个文件真正走完网络下载，而不是从缓存或本地复用。"""
    global _download_files
    with _lock:
        _download_files += 1


def note_cache_hit(count: int) -> None:
    """内容缓存命中：文件从 cache/content 直接落盘，未联网。"""
    value = int(count or 0)
    if value <= 0:
        return
    global _cache_bytes, _cache_hits
    with _lock:
        _cache_bytes += value
        _cache_hits += 1


def note_lan_hit(count: int) -> None:
    """局域网缓存命中：文件从邻居机器取得，未走互联网。"""
    value = int(count or 0)
    if value <= 0:
        return
    global _lan_bytes, _lan_hits
    with _lock:
        _lan_bytes += value
        _lan_hits += 1


def note_local_reuse(count: int) -> None:
    """目标位置已有校验正确的文件，直接跳过下载。"""
    value = int(count or 0)
    if value <= 0:
        return
    global _local_bytes, _local_hits
    with _lock:
        _local_bytes += value
        _local_hits += 1


def note_retry() -> None:
    """批量下载里单个文件失败后的整文件重试。"""
    global _retries
    with _lock:
        _retries += 1


def snapshot() -> dict[str, object]:
    """当前累计值；命中率按字节计算，没有任何流量时为 None。"""
    with _lock:
        download_bytes = _download_bytes
        download_files = _download_files
        cache_bytes = _cache_bytes
        cache_hits = _cache_hits
        lan_bytes = _lan_bytes
        lan_hits = _lan_hits
        local_bytes = _local_bytes
        local_hits = _local_hits
        retries = _retries
        started = _started
    reused_bytes = cache_bytes + lan_bytes + local_bytes
    total_bytes = reused_bytes + download_bytes
    reuse_requests = cache_hits + lan_hits
    request_total = reuse_requests + download_files
    return {
        "started": started,
        "elapsed": max(0.0, time.time() - started),
        "download_bytes": download_bytes,
        "download_files": download_files,
        "cache_bytes": cache_bytes,
        "cache_hits": cache_hits,
        "lan_bytes": lan_bytes,
        "lan_hits": lan_hits,
        "local_bytes": local_bytes,
        "local_hits": local_hits,
        "retries": retries,
        "reused_bytes": reused_bytes,
        "total_bytes": total_bytes,
        "hit_rate": (reused_bytes / total_bytes) if total_bytes else None,
        "cache_hit_rate": (
            reuse_requests / request_total if request_total else None
        ),
    }


def reset() -> None:
    """测试与“清零统计”用：清空内存计数并重新开始计时。"""
    global _started, _download_bytes, _download_files
    global _cache_bytes, _cache_hits, _lan_bytes, _lan_hits
    global _local_bytes, _local_hits, _retries
    with _lock:
        _started = time.time()
        _download_bytes = 0
        _download_files = 0
        _cache_bytes = 0
        _cache_hits = 0
        _lan_bytes = 0
        _lan_hits = 0
        _local_bytes = 0
        _local_hits = 0
        _retries = 0
