"""下载线路镜像。

GitHub Releases 与 GitHub Pages 在国内经常被限速甚至间歇性不可达。
这里为同一个文件生成多条等价线路：

- GitHub Releases：原地址 + 公共加速镜像（ghfast / gh-proxy 等）；
- 本项目的 GitHub Pages：原地址 + jsDelivr 的 gh 端点。

镜像只在整条线路失败时切换，且所有内容仍要经过调用方的哈希校验，
镜像本身不被信任。每条线路的真实吞吐记录在磁盘上，下次优先走更快的
线路；连续失败的线路会短暂熔断，避免每次都在坏线路上浪费时间。
"""

from __future__ import annotations

import json
import threading
import time
from urllib.parse import urlsplit

from .config import APP_DIR

STATE_PATH = APP_DIR / "cache" / "mirror_routes.json"
FAILURE_THRESHOLD = 2
FAILURE_COOLDOWN = 10 * 60
THROUGHPUT_MIN_SAMPLE = 512 * 1024
THROUGHPUT_ALPHA = 0.35

# 同一线路在小文件和大文件上的表现经常不是一回事：小文件看首字节
# 延迟，大文件看持续带宽。把实测吞吐按目标大小分档记录，下载大文件
# 时优先参考大文件样本，避免一条“小文件快、大文件慢”的线路被选中。
BUCKET_SMALL_MAX = 4 * 1024 * 1024
BUCKET_MID_MAX = 64 * 1024 * 1024
_SIZE_BUCKETS = ("small", "mid", "large")
# prefer_mirror 只在直连没有实测样本、直连实测明显偏慢，或镜像实测
# 明显更快时才把镜像整体提前；直连本来就快时不要被慢镜像拖回去。
PREFER_MIRROR_DIRECT_FLOOR = 1.0
PREFER_MIRROR_MIN_GAIN = 1.2

PAGES_HOST = "lfelkeea.github.io"
PAGES_PATH_PREFIX = "/darkitten-launcher/"
PAGES_REPO = "LFELKEEA/darkitten-launcher"

# GitHub Releases 公共加速镜像，用法都是“镜像前缀 + 原始完整地址”。
# 顺序即默认优先级（2026-12 实测：gh-proxy ~340 KB/s、ghproxy.net
# ~80 KB/s、ghfast 与 moeyy 超时；直连 GitHub 只有 ~2 KB/s）。
# 运行时还会按每条线路的实测吞吐重新排序、连续失败的线路短暂熔断。
GH_MIRRORS = (
    "https://gh-proxy.com/",
    "https://ghproxy.net/",
    "https://ghfast.top/",
    "https://github.moeyy.xyz/",
)

_MIRROR_HOSTS = {
    (urlsplit(prefix).hostname or "").lower() for prefix in GH_MIRRORS
}

# note_result 持锁期间还会通过 _read_state/_write_state 再进入同锁，
# 必须用可重入锁，否则第一次记录结果就会死锁。
_lock = threading.RLock()
_state_cache: dict | None = None


def _default_state() -> dict:
    return {"routes": {}}


def _read_state() -> dict:
    global _state_cache
    with _lock:
        if _state_cache is not None:
            return _state_cache
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        data = _default_state()
    if not isinstance(data, dict) or not isinstance(data.get("routes"), dict):
        data = _default_state()
    with _lock:
        _state_cache = data
    return data


def _write_state(state: dict) -> None:
    global _state_cache
    with _lock:
        _state_cache = state
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
        temp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        temp.replace(STATE_PATH)
    except OSError:
        pass


def route_key(url: str) -> str:
    """把候选地址归类到线路名：direct / jsdelivr / 镜像域名。"""
    try:
        host = (urlsplit(str(url or "")).hostname or "").lower()
    except Exception:
        return "direct"
    if host == "cdn.jsdelivr.net":
        return "jsdelivr"
    if host in _MIRROR_HOSTS:
        return host
    return "direct"


def route_label(url: str) -> str:
    key = route_key(url)
    if key == "direct":
        return "原线路"
    if key == "jsdelivr":
        return "jsDelivr"
    return key


def size_bucket(size: int) -> str:
    """按目标文件大小给实测样本分档；0 表示大小未知。"""
    size = int(size or 0)
    if size <= 0:
        return ""
    if size < BUCKET_SMALL_MAX:
        return "small"
    if size < BUCKET_MID_MAX:
        return "mid"
    return "large"


def _entry_mbps(entry: dict, bucket: str) -> float:
    """取该线路的参考吞吐：有同档样本用同档，否则退回整体样本。"""
    if bucket:
        sizes = entry.get("sizes")
        if isinstance(sizes, dict):
            sub = sizes.get(bucket)
            if isinstance(sub, dict):
                value = float(sub.get("mbps") or 0.0)
                if value > 0:
                    return value
    return float(entry.get("mbps") or 0.0)


def _pairs(url: str) -> list[tuple[str, str]]:
    """生成 (线路名, 候选地址) 列表，未排序。"""
    url = str(url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        return [("direct", url)] if url else []
    pairs: list[tuple[str, str]] = [("direct", url)]
    try:
        parts = urlsplit(url)
    except Exception:
        return pairs
    host = (parts.hostname or "").lower()
    if host == "github.com":
        for prefix in GH_MIRRORS:
            pairs.append((route_key(prefix), prefix + url))
    elif host == PAGES_HOST and parts.path.startswith(PAGES_PATH_PREFIX):
        relative = parts.path[len(PAGES_PATH_PREFIX):]
        if relative:
            pairs.append(
                (
                    "jsdelivr",
                    f"https://cdn.jsdelivr.net/gh/{PAGES_REPO}@gh-pages/"
                    + relative
                    + (("?" + parts.query) if parts.query else ""),
                )
            )
    return pairs


def candidates(
    url: str, *, prefer_mirror: bool = False, size: int = 0
) -> list[str]:
    """返回该地址的所有可用线路，按“上次实测速度”排序。

    prefer_mirror=True 时，未测速的镜像线路排在原地址前面——适合
    版本号固定、内容不可变的大文件；清单类文件保持原地址优先，
    避免 jsDelivr 的 CDN 缓存让用户多等几天才看到更新。

    size 是目标文件大小：已知时优先使用同档大小的实测吞吐排序，
    没有同档样本再退回该线路的整体吞吐。
    """
    pairs = _pairs(url)
    if len(pairs) <= 1:
        return [candidate for _key, candidate in pairs]

    now = time.time()
    bucket = size_bucket(size)
    routes = _read_state().get("routes") or {}
    measured: list[tuple[float, str, str]] = []
    untested: list[tuple[str, str]] = []
    troubled: list[tuple[str, str]] = []
    blocked: list[tuple[str, str]] = []
    for key, candidate in pairs:
        entry = routes.get(key) or {}
        if float(entry.get("blocked_until") or 0) > now:
            blocked.append((key, candidate))
            continue
        mbps = _entry_mbps(entry, bucket)
        if mbps > 0:
            measured.append((mbps, key, candidate))
            continue
        if entry.get("failures"):
            troubled.append((key, candidate))
            continue
        untested.append((key, candidate))

    measured.sort(key=lambda item: item[0], reverse=True)
    front: list[tuple[str, str]] = [
        (key, candidate) for _mbps, key, candidate in measured
    ] + untested
    if prefer_mirror:
        # 直连没有一手样本、直连实测低于可用下限，或镜像实测快出 20%
        # 以上时才优先镜像；直连已经跑得比镜像快时保持吞吐排序。
        direct_mbps = next(
            (mbps for mbps, key, _candidate in measured if key == "direct"),
            0.0,
        )
        mirror_mbps = max(
            (mbps for mbps, key, _candidate in measured if key != "direct"),
            default=0.0,
        )
        if (
            direct_mbps <= 0
            or direct_mbps < PREFER_MIRROR_DIRECT_FLOOR
            or mirror_mbps > direct_mbps * PREFER_MIRROR_MIN_GAIN
        ):
            # 稳定排序：镜像线路整体提到原地址之前，内部仍按实测吞吐。
            front.sort(key=lambda item: item[0] == "direct")
    order = front + troubled + blocked
    return [candidate for _key, candidate in order]


def note_result(
    url: str, success: bool, size: int = 0, seconds: float = 0.0
) -> None:
    """记录一次线路下载结果：成功刷新吞吐，失败累计熔断。"""
    key = route_key(url)
    now = time.time()
    with _lock:
        state = _read_state()
        routes = state.setdefault("routes", {})
        entry = routes.setdefault(key, {})
        if success:
            entry["failures"] = 0
            entry["blocked_until"] = 0.0
            entry["checked_at"] = now
            if seconds > 0 and size >= THROUGHPUT_MIN_SAMPLE:
                mbps = size / seconds / 1024 / 1024
                previous = float(entry.get("mbps") or 0.0)
                entry["mbps"] = (
                    mbps
                    if previous <= 0
                    else previous * (1 - THROUGHPUT_ALPHA) + mbps * THROUGHPUT_ALPHA
                )
                bucket = size_bucket(size)
                if bucket:
                    sizes = entry.get("sizes")
                    if not isinstance(sizes, dict):
                        sizes = {}
                        entry["sizes"] = sizes
                    sub = sizes.get(bucket)
                    if not isinstance(sub, dict):
                        sub = {}
                        sizes[bucket] = sub
                    sub_previous = float(sub.get("mbps") or 0.0)
                    sub["mbps"] = (
                        mbps
                        if sub_previous <= 0
                        else sub_previous * (1 - THROUGHPUT_ALPHA)
                        + mbps * THROUGHPUT_ALPHA
                    )
                    sub["samples"] = int(sub.get("samples") or 0) + 1
                    sub["checked_at"] = now
        else:
            failures = int(entry.get("failures") or 0) + 1
            entry["checked_at"] = now
            if failures >= FAILURE_THRESHOLD:
                entry["blocked_until"] = now + FAILURE_COOLDOWN
                entry["failures"] = 0
            else:
                entry["failures"] = failures
        _write_state(state)


def reset() -> None:
    """清空线路统计（诊断/设置页用）。"""
    _write_state(_default_state())
