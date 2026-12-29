"""文件哈希结果缓存：大小与修改时间没变就不再读整份文件。

整合包导出、增量包和缓存校验会对同一批 JAR / ZIP 反复算 SHA-1 与
SHA-256。这里把结果按绝对路径存下来，命中条件与内容缓存一致：
文件大小和 ``st_mtime_ns`` 都没变才复用。缓存只是加速，读写失败一律
静默回退到完整计算。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Iterable

from .config import APP_DIR

DEFAULT_PATH = APP_DIR / "cache" / "file_hashes.json"
MAX_ENTRIES = 200_000
_FORMAT = 1

_lock = threading.RLock()
_path: Path = DEFAULT_PATH
_entries: dict[str, dict[str, object]] | None = None
_dirty = False


def configure(path: Path | str | None = None) -> None:
    """测试或按实例切换缓存文件；传 None 恢复默认位置。"""
    global _path, _entries, _dirty
    with _lock:
        target = DEFAULT_PATH if path is None else Path(path)
        if target == _path and _entries is not None:
            return
        _path = target
        _entries = None
        _dirty = False


def _load_locked() -> dict[str, dict[str, object]]:
    global _entries
    if _entries is not None:
        return _entries
    entries: dict[str, dict[str, object]] = {}
    try:
        raw = json.loads(_path.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
    if isinstance(raw, dict) and int(raw.get("format") or 0) == _FORMAT:
        items = raw.get("entries")
        if isinstance(items, dict):
            for key, value in items.items():
                if not isinstance(value, dict):
                    continue
                try:
                    size = int(value.get("size") or 0)
                    mtime = int(value.get("mtime") or 0)
                except (TypeError, ValueError):
                    continue
                sha1 = str(value.get("sha1") or "")
                sha256 = str(value.get("sha256") or "")
                if not sha1 or not sha256 or size < 0:
                    continue
                entries[str(key)] = {
                    "size": size,
                    "mtime": mtime,
                    "sha1": sha1,
                    "sha256": sha256,
                    "saved": float(value.get("saved") or 0.0),
                }
    _entries = entries
    return entries


def _stat(path: Path) -> tuple[int, int] | None:
    try:
        info = Path(path).stat()
    except OSError:
        return None
    return int(info.st_size), int(info.st_mtime_ns)


def lookup(
    path: Path | str, *, stat: tuple[int, int] | None = None
) -> tuple[str, str, int] | None:
    """命中时返回 ``(sha1, sha256, size)``。"""
    target = Path(path)
    current = stat if stat is not None else _stat(target)
    if current is None:
        return None
    size, mtime = current
    key = str(target)
    with _lock:
        entry = _load_locked().get(key)
        if entry is None:
            return None
        if int(entry.get("size") or 0) != size:
            return None
        if int(entry.get("mtime") or 0) != mtime:
            return None
        sha1 = str(entry.get("sha1") or "")
        sha256 = str(entry.get("sha256") or "")
        if not sha1 or not sha256:
            return None
        return sha1, sha256, size


def remember(
    path: Path | str,
    sha1: str,
    sha256: str,
    *,
    size: int | None = None,
    stat: tuple[int, int] | None = None,
) -> None:
    target = Path(path)
    current = stat if stat is not None else _stat(target)
    if current is None:
        return
    actual_size, mtime = current
    digest1 = str(sha1 or "")
    digest256 = str(sha256 or "")
    if not digest1 or not digest256:
        return
    if size is not None and int(size) != actual_size:
        return
    key = str(target)
    with _lock:
        entries = _load_locked()
        entries[key] = {
            "size": actual_size,
            "mtime": mtime,
            "sha1": digest1,
            "sha256": digest256,
            "saved": time.time(),
        }
        global _dirty
        _dirty = True
        if len(entries) > MAX_ENTRIES:
            _prune_locked(entries)


def _prune_locked(entries: dict[str, dict[str, object]]) -> None:
    overflow = len(entries) - MAX_ENTRIES
    if overflow <= 0:
        return
    oldest = sorted(
        entries.items(), key=lambda item: float(item[1].get("saved") or 0.0)
    )[:overflow]
    for key, _value in oldest:
        entries.pop(key, None)


def flush() -> bool:
    """把缓存原子写回磁盘；返回是否真的写了。"""
    global _dirty
    with _lock:
        if not _dirty or _entries is None:
            return False
        payload = {
            "format": _FORMAT,
            "entries": _entries,
        }
        directory = _path.parent
        temp = _path.with_name(f".{_path.name}.{os.getpid()}.tmp")
        try:
            directory.mkdir(parents=True, exist_ok=True)
            temp.write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(temp, _path)
            _dirty = False
            return True
        except OSError:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
            return False


def clear() -> None:
    global _entries, _dirty
    with _lock:
        _entries = {}
        _dirty = True


def stats() -> dict[str, int]:
    with _lock:
        entries = _load_locked()
        return {"entries": len(entries)}


def warm(paths: Iterable[Path | str]) -> int:
    """批量查询，返回命中数量；只用于统计和测试。"""
    hits = 0
    for path in paths:
        if lookup(path) is not None:
            hits += 1
    return hits
