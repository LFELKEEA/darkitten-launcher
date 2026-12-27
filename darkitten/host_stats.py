"""按下载主机族统计真实网络表现。

延迟探针只能说明“连得上”，不能说明“传得快”。国内到 Mojang、Modrinth、
CurseForge、Maven、Paper 的线路差异很大，同一运营商在不同时段也会变化，
所以这里记录每次真实传输的吞吐、首字节时间（TTFB）、成功率和 429，
下一批文件按实测结果调整分段连接数，而不是只看一个全局档位。

统计只保存在本机 ``cache/host_stats.json``，不上报任何地址或内容。
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .config import APP_DIR

STATE_PATH = APP_DIR / "cache" / "host_stats.json"
STATE_TTL = 24 * 3600.0
MIN_SAMPLE_BYTES = 64 * 1024
MIN_TTFB_BYTES = 1024
_ALPHA = 0.35
_WINDOW = 12
_SAVE_INTERVAL = 3.0

FAMILY_LABELS = {
    "mojang": "Mojang 官方",
    "bmclapi": "BMCLAPI",
    "modrinth": "Modrinth",
    "curseforge": "CurseForge",
    "maven": "Maven",
    "paper": "Paper",
    "github": "GitHub",
    "other": "其他",
}

# 顺序有讲究：bmclapi 同时是 bangbang93.com，先归类镜像再判断 Mojang。
_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("bmclapi", ("bmclapi", "bangbang93.com")),
    (
        "modrinth",
        ("modrinth.com", "modrinth.tech", "modrinth.dev"),
    ),
    (
        "curseforge",
        ("forgecdn.net", "curseforge.com", "curseforge.gg"),
    ),
    (
        "paper",
        ("papermc.io", "paper-api", "fill.papermc", "papermc"),
    ),
    (
        "maven",
        (
            "repo1.maven.org",
            "repo.maven.apache.org",
            "maven.apache.org",
            "maven.fabricmc.net",
            "maven.minecraftforge.net",
            "maven.neoforged.net",
            "libraries.minecraft.net",
            "files.minecraftforge.net",
            "gradle.org",
        ),
    ),
    (
        "mojang",
        (
            "mojang.com",
            "minecraft.net",
            "minecraftservices.com",
            "piston-data",
        ),
    ),
    (
        "github",
        (
            "github.com",
            "githubusercontent.com",
            "github.io",
            "githubassets.com",
        ),
    ),
)


def family_for_host(host: str) -> str:
    text = str(host or "").strip().lower()
    if not text:
        return "other"
    for family, patterns in _PATTERNS:
        if any(pattern in text for pattern in patterns):
            return family
    return "other"


def family_for_url(url: str) -> str:
    try:
        host = urlsplit(str(url or "")).hostname or ""
    except Exception:
        return "other"
    return family_for_host(host)


def _is_local_host(url: str) -> bool:
    """本机/局域网地址不做公网质量限流，避免拖慢局域网缓存。"""
    try:
        host = (urlsplit(str(url or "")).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return True
    try:
        import ipaddress

        address = ipaddress.ip_address(host)
        return address.is_private or address.is_loopback
    except ValueError:
        return False


@dataclass
class HostStat:
    family: str
    throughput: float = 0.0
    ttfb_ms: float = 0.0
    samples: int = 0
    successes: int = 0
    failures: int = 0
    rate_limited_until: float = 0.0
    last_error: str = ""
    updated: float = 0.0
    outcomes: list[bool] = field(default_factory=list)

    @property
    def success_rate(self) -> float:
        if not self.outcomes:
            return 1.0
        return sum(1 for item in self.outcomes if item) / len(self.outcomes)

    @property
    def rate_limited(self) -> bool:
        return self.rate_limited_until > time.time()

    def quality(self) -> float:
        """0.2–1.25 的质量系数；没有样本时保持 1.0，不做猜测。"""
        if self.samples <= 0 and not self.outcomes:
            return 1.0
        quality = 1.0
        if self.throughput > 0:
            # 4 MB/s 视为满速，0.5 MB/s 以下明显降并发。
            ratio = max(0.0, min(1.0, self.throughput / 4.0))
            quality *= 0.45 + ratio * 0.8
        if self.ttfb_ms > 0:
            if self.ttfb_ms >= 6000:
                quality *= 0.55
            elif self.ttfb_ms >= 3000:
                quality *= 0.72
            elif self.ttfb_ms >= 1500:
                quality *= 0.88
        if len(self.outcomes) >= 6 and self.success_rate < 0.5:
            quality *= 0.5
        if self.rate_limited:
            quality *= 0.25
        return max(0.2, min(1.25, quality))


_lock = threading.RLock()
_stats: dict[str, HostStat] = {}
_loaded = False
_last_save = 0.0


def _load() -> None:
    global _loaded
    with _lock:
        if _loaded:
            return
        _loaded = True
    try:
        data = json.loads(Path(STATE_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return
    if not isinstance(data, dict):
        return
    updated = float(data.get("updated") or 0)
    if not updated or time.time() - updated > STATE_TTL:
        return
    entries = data.get("hosts")
    if not isinstance(entries, dict):
        return
    with _lock:
        for family, raw in entries.items():
            if not isinstance(raw, dict):
                continue
            try:
                stat = HostStat(
                    family=str(family),
                    throughput=max(0.0, float(raw.get("throughput") or 0)),
                    ttfb_ms=max(0.0, float(raw.get("ttfb_ms") or 0)),
                    samples=max(0, int(raw.get("samples") or 0)),
                    successes=max(0, int(raw.get("successes") or 0)),
                    failures=max(0, int(raw.get("failures") or 0)),
                    rate_limited_until=max(
                        0.0, float(raw.get("rate_limited_until") or 0)
                    ),
                    last_error=str(raw.get("last_error") or "")[:200],
                    updated=float(raw.get("updated") or 0),
                    outcomes=[bool(item) for item in raw.get("outcomes") or []][
                        -_WINDOW:
                    ],
                )
            except (TypeError, ValueError):
                continue
            if stat.family:
                _stats[stat.family] = stat


def _save(force: bool = False) -> None:
    global _last_save
    now = time.time()
    with _lock:
        if not force and now - _last_save < _SAVE_INTERVAL:
            return
        _last_save = now
        payload = {
            "updated": now,
            "hosts": {
                family: asdict(stat)
                for family, stat in _stats.items()
            },
        }
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
        temp.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        temp.replace(STATE_PATH)
    except OSError:
        pass


def _entry(family: str) -> HostStat:
    _load()
    with _lock:
        stat = _stats.get(family)
        if stat is None:
            stat = HostStat(family=family)
            _stats[family] = stat
        return stat


def _is_rate_limit(error: object) -> bool:
    text = str(error or "").lower()
    return (
        "http error 429" in text
        or "too many requests" in text
        or "请求过于频繁" in str(error or "")
        or "限流" in str(error or "")
    )


def _ignored_failure(error: object) -> bool:
    text = str(error or "").lower()
    return any(
        token in text
        for token in ("sha1", "校验", "取消", "cancel", "空间", "no space")
    )


def note_ttfb(url: str, milliseconds: float) -> None:
    if milliseconds <= 0:
        return
    stat = _entry(family_for_url(url))
    with _lock:
        stat.ttfb_ms = (
            float(milliseconds)
            if stat.ttfb_ms <= 0
            else stat.ttfb_ms * (1 - _ALPHA) + float(milliseconds) * _ALPHA
        )
        stat.updated = time.time()


def note_download(url: str, size: int, seconds: float, ttfb_ms: float = 0.0) -> None:
    """记录一次成功传输；小文件只更新 TTFB，不污染吞吐样本。"""
    stat = _entry(family_for_url(url))
    now = time.time()
    with _lock:
        if ttfb_ms > 0:
            stat.ttfb_ms = (
                float(ttfb_ms)
                if stat.ttfb_ms <= 0
                else stat.ttfb_ms * (1 - _ALPHA) + float(ttfb_ms) * _ALPHA
            )
        if size >= MIN_SAMPLE_BYTES and seconds > 0:
            mbps = size / seconds / 1024 / 1024
            stat.throughput = (
                mbps
                if stat.throughput <= 0
                else stat.throughput * (1 - _ALPHA) + mbps * _ALPHA
            )
            stat.samples += 1
        stat.successes += 1
        stat.rate_limited_until = 0.0
        stat.outcomes.append(True)
        if len(stat.outcomes) > _WINDOW:
            del stat.outcomes[:-_WINDOW]
        stat.updated = now
    _save()


def note_failure(url: str, error: object = "") -> None:
    if _ignored_failure(error):
        return
    stat = _entry(family_for_url(url))
    now = time.time()
    with _lock:
        if _is_rate_limit(error):
            stat.rate_limited_until = max(
                stat.rate_limited_until, now + 60.0
            )
        else:
            stat.failures += 1
        stat.last_error = str(error or "")[:200]
        stat.outcomes.append(False)
        if len(stat.outcomes) > _WINDOW:
            del stat.outcomes[:-_WINDOW]
        stat.updated = now
    _save()


def connection_factor(urls: list[str] | tuple[str, ...]) -> float:
    """多条候选线路时取表现最好的线路；全部被限流才整体降并发。"""
    urls = [str(url) for url in urls if url]
    if urls and all(_is_local_host(url) for url in urls):
        return 1.0
    families: list[str] = []
    for url in urls:
        family = family_for_url(url)
        if family not in families:
            families.append(family)
    if not families:
        return 1.0
    stats = [_entry(family) for family in families]
    usable = [stat for stat in stats if not stat.rate_limited]
    pool = usable or stats
    return max(stat.quality() for stat in pool)


def cap_connections(
    urls: list[str] | tuple[str, ...], desired: int
) -> int:
    try:
        count = max(1, int(desired))
    except (TypeError, ValueError):
        count = 1
    factor = connection_factor([str(url) for url in urls if url])
    return max(1, min(count, int(round(count * factor))))


def summary() -> list[dict[str, object]]:
    _load()
    now = time.time()
    with _lock:
        stats = list(_stats.values())
    result: list[dict[str, object]] = []
    for stat in sorted(stats, key=lambda item: item.throughput, reverse=True):
        result.append(
            {
                "family": stat.family,
                "label": FAMILY_LABELS.get(stat.family, stat.family),
                "throughput_mbps": round(stat.throughput, 2),
                "ttfb_ms": round(stat.ttfb_ms),
                "samples": stat.samples,
                "success_rate": round(stat.success_rate, 2),
                "rate_limited": stat.rate_limited_until > now,
                "last_error": stat.last_error,
            }
        )
    return result


def summary_text() -> str:
    rows = summary()
    if not rows:
        return "暂无主机实测数据"
    parts: list[str] = []
    for row in rows[:5]:
        label = str(row["label"])
        if row["rate_limited"]:
            parts.append(f"{label}=限流")
        elif row["throughput_mbps"]:
            parts.append(f"{label}={row['throughput_mbps']} MB/s")
        elif row["ttfb_ms"]:
            parts.append(f"{label}={row['ttfb_ms']} ms")
        else:
            parts.append(f"{label}=未知")
    return " · ".join(parts)


def reset() -> None:
    with _lock:
        _stats.clear()
        _last_save = 0.0
    try:
        Path(STATE_PATH).unlink(missing_ok=True)
    except OSError:
        pass


def _reset_for_tests() -> None:
    """测试用：清空内存并允许重新读盘，不删除用户的统计文件。"""
    global _loaded
    with _lock:
        _stats.clear()
        _loaded = True
