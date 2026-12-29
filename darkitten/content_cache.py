"""按内容哈希复用的本地文件缓存。

同一个 Mod / 依赖库经常会在不同版本、不同整合包里重复出现。以前每次
导入都要重新下载或从别的实例复制一份；这里把校验通过的文件按 SHA-1
存一份，下一次直接硬链接到目标位置（跨盘或文件系统不支持时退回复制），
写入仍然是临时文件 + 原子替换，不会留下半个文件。

缓存只保存启动器已经校验过的内容；命中时核对大小与修改时间，
两者都没变就跳过整文件哈希，文件被改动或侧车缺失时才完整校验
SHA-1，避免磁盘损坏或外部改动把坏文件带进游戏目录。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path

from . import download_telemetry
from .config import APP_DIR

DEFAULT_ROOT = APP_DIR / "cache" / "content"
MIN_CACHE_BYTES = 256 * 1024
DEFAULT_LIMIT_BYTES = 8 * 1024 * 1024 * 1024

_lock = threading.RLock()
_enabled = True
_root = DEFAULT_ROOT
_limit_bytes = DEFAULT_LIMIT_BYTES
_ingest_count = 0
# 同一哈希只允许一个任务真正下载/写入，其余任务等它完成后直接复用。
_inflight: dict[str, threading.Lock] = {}


def configure(
    *,
    enabled: bool | None = None,
    limit_mb: int | None = None,
    root: Path | str | None = None,
) -> None:
    global _enabled, _limit_bytes, _root
    with _lock:
        if enabled is not None:
            _enabled = bool(enabled)
        if limit_mb is not None:
            try:
                value = max(0, int(limit_mb))
            except (TypeError, ValueError):
                value = 0
            _limit_bytes = value * 1024 * 1024 if value else DEFAULT_LIMIT_BYTES
        if root is not None:
            _root = Path(root)


def enabled() -> bool:
    with _lock:
        return _enabled


def root() -> Path:
    with _lock:
        return _root


def _entry_path(sha1: str) -> Path:
    digest = str(sha1 or "").strip().lower()
    if len(digest) != 40:
        return Path()
    return root() / "sha1" / digest[:2] / digest


def _meta_path(entry: Path) -> Path:
    return entry.with_name(entry.name + ".json")


def _read_meta(entry: Path) -> dict:
    try:
        data = json.loads(_meta_path(entry).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_meta(entry: Path, meta: dict) -> None:
    try:
        _meta_path(entry).write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8"
        )
    except OSError:
        pass


def lookup(
    sha1: str, size: int = 0, *, verify: bool = True
) -> Path | None:
    """返回缓存文件；大小或哈希不符时清掉这条坏缓存。

    每次命中都重算整文件 SHA-1 会把 8 GB 缓存变成实打实的磁盘读放大，
    所以侧车文件记录入库时的大小与修改时间：两者都没变就跳过哈希，
    文件被改动或侧车缺失时才完整校验，校验通过后补写侧车。
    """
    if not enabled():
        return None
    entry = _entry_path(sha1)
    if not entry.name:
        return None
    digest = str(sha1 or "").strip().lower()
    try:
        if not entry.is_file():
            return None
        stat = entry.stat()
    except OSError:
        return None
    actual = stat.st_size
    if size and actual != int(size):
        _discard(entry)
        return None
    if verify:
        meta = _read_meta(entry)
        if not (
            str(meta.get("sha1") or "").lower() == digest
            and int(meta.get("size") or 0) == actual
            and int(meta.get("mtime_ns") or 0) == stat.st_mtime_ns
        ):
            if not _sha1_matches(entry, digest):
                _discard(entry)
                return None
            _write_meta(
                entry,
                {
                    "sha1": digest,
                    "sha256": str(meta.get("sha256") or "").lower(),
                    "size": actual,
                    "mtime_ns": stat.st_mtime_ns,
                    "created": float(meta.get("created") or time.time()),
                },
            )
    return entry


def has(sha1: str, size: int = 0) -> bool:
    return lookup(sha1, size) is not None


def materialize(
    sha1: str,
    dest: Path,
    size: int = 0,
    *,
    verify: bool = True,
) -> bool:
    """把缓存文件放到 dest；先写临时文件再原子替换。"""
    entry = lookup(sha1, size, verify=verify)
    if entry is None:
        return False
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.cache")
    try:
        try:
            os.link(entry, temp)
        except OSError:
            shutil.copy2(entry, temp)
        os.replace(temp, dest)
    except OSError:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    try:
        actual = dest.stat().st_size
    except OSError:
        actual = int(size or 0)
    download_telemetry.note_cache_hit(actual)
    return True


def ingest(
    source: Path,
    sha1: str,
    *,
    sha256: str = "",
    size: int = 0,
    verify: bool = False,
) -> Path | None:
    """把已校验文件放入缓存。同盘优先硬链接，跨盘退回复制。"""
    if not enabled():
        return None
    source = Path(source)
    digest = str(sha1 or "").strip().lower()
    if len(digest) != 40 or not source.is_file():
        return None
    try:
        actual = source.stat().st_size
    except OSError:
        return None
    if size and actual != int(size):
        return None
    if actual < MIN_CACHE_BYTES:
        return None
    if verify and not _sha1_matches(source, digest):
        return None
    entry = _entry_path(digest)
    entry.parent.mkdir(parents=True, exist_ok=True)
    if entry.is_file():
        try:
            if entry.stat().st_size == actual:
                return entry
        except OSError:
            pass
    temp = entry.with_name(f".{entry.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        try:
            os.link(source, temp)
        except OSError:
            shutil.copy2(source, temp)
        os.replace(temp, entry)
    except OSError:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    try:
        mtime_ns = entry.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    _write_meta(
        entry,
        {
            "sha1": digest,
            "sha256": str(sha256 or "").lower(),
            "size": actual,
            "mtime_ns": mtime_ns,
            "created": time.time(),
        },
    )
    global _ingest_count
    with _lock:
        _ingest_count += 1
        should_prune = _ingest_count % 32 == 0
    if should_prune:
        threading.Thread(
            target=prune, name="dkl-cache-prune", daemon=True
        ).start()
    return entry


def file_lock(sha1: str) -> threading.Lock:
    """同一哈希的下载单飞锁；空哈希返回一次性锁（不参与合并）。"""
    digest = str(sha1 or "").strip().lower()
    if not digest:
        return threading.Lock()
    with _lock:
        lock = _inflight.get(digest)
        if lock is None:
            lock = threading.Lock()
            _inflight[digest] = lock
        return lock


def release_lock(sha1: str, lock: threading.Lock) -> None:
    digest = str(sha1 or "").strip().lower()
    with _lock:
        if _inflight.get(digest) is lock and not lock.locked():
            _inflight.pop(digest, None)


def stats() -> dict[str, object]:
    base = root()
    count = 0
    total = 0
    try:
        for path in base.rglob("*"):
            if not path.is_file() or path.name.endswith(".json"):
                continue
            try:
                total += path.stat().st_size
                count += 1
            except OSError:
                continue
    except OSError:
        pass
    with _lock:
        limit = _limit_bytes
    return {
        "root": str(base),
        "files": count,
        "bytes": total,
        "limit_bytes": limit,
    }


def prune(limit_bytes: int | None = None) -> tuple[int, int]:
    """按最后访问时间清理超出上限的缓存，返回 (删除数, 释放字节)。"""
    base = root()
    with _lock:
        limit = _limit_bytes if limit_bytes is None else max(0, int(limit_bytes))
    entries: list[tuple[float, int, Path]] = []
    total = 0
    try:
        for path in base.rglob("*"):
            if not path.is_file() or path.name.endswith(".json"):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            entries.append((stat.st_atime or stat.st_mtime, stat.st_size, path))
            total += stat.st_size
    except OSError:
        return 0, 0
    if limit <= 0 or total <= limit:
        return 0, 0
    entries.sort(key=lambda item: item[0])
    removed = 0
    freed = 0
    for _atime, size, path in entries:
        if total <= limit:
            break
        try:
            path.unlink()
            _meta_path(path).unlink(missing_ok=True)
        except OSError:
            continue
        total -= size
        freed += size
        removed += 1
    return removed, freed


def clear() -> tuple[int, int]:
    """清空缓存（设置页手动清理用），返回 (数量, 字节)。"""
    base = root()
    removed = 0
    freed = 0
    try:
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            try:
                size = path.stat().st_size
                path.unlink()
            except OSError:
                continue
            removed += 1
            freed += size
    except OSError:
        pass
    return removed, freed


def _discard(entry: Path) -> None:
    try:
        entry.unlink(missing_ok=True)
        _meta_path(entry).unlink(missing_ok=True)
    except OSError:
        pass


def _sha1_matches(path: Path, expected: str) -> bool:
    digest = hashlib.sha1()
    try:
        with Path(path).open("rb") as fp:
            while True:
                chunk = fp.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return False
    return digest.hexdigest().lower() == str(expected).lower()
