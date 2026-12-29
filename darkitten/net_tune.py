"""网络质量自适应。

启动器原先对所有网络用同一组参数：8 秒超时、3 次重试、4 个连接。
网络好时偏保守，网络差时又太激进——丢包严重的链路上会不断整段重来。

这里先探测官方源与镜像源的可达性和延迟，分成四档：

- ``fast``    延迟低：多用并发，缩短卡死判定；
- ``normal``  默认档；
- ``weak``    延迟高或有丢包：减少并发、放宽超时、增加重试；
- ``offline`` 完全连不上：优先使用本地缓存，只做少量尝试。

运行中还会根据下载成功/失败自动升降档。探测结果缓存十分钟，避免每次
下载都重新测速。对外函数都保证不抛异常，网络探测失败不能影响主流程。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import APP_DIR, APP_VERSION

_log = logging.getLogger(__name__)

CACHE_PATH = APP_DIR / "cache" / "net_profile.json"
PROFILE_TTL = 600.0
# 探测失败时网络可能只是短暂抖动，缓存短一点，恢复后尽快回到正常并发。
OFFLINE_TTL = 120.0
# 运行中自动调整出来的档位只短期有效：一次坏导入不应该污染接下来
# 十分钟的所有下载，重启或重新导入时尽快回到实测档位。
AUTO_TTL = 60.0
PROBE_TIMEOUT = 2.5

PROBE_URLS = (
    ("https://piston-meta.mojang.com/mc/game/version_manifest_v2.json", "official"),
    ("https://bmclapi2.bangbang93.com/mc/game/version_manifest_v2.json", "bmclapi"),
)

LEVELS = ("offline", "weak", "normal", "fast")

# 每档的下载参数。弱网的核心思路是“少并发、长超时、多重试”：
# 并发一多反而互相抢带宽，超时太短会让本可以传完的分段反复作废。
# 良好/一般网络的并发上限参考 PCL2（默认约 64 个下载线程）适度提高，
# 卡死的连接由 downloader 的低速早断逻辑及时踢掉，不会长期占着名额。
_TUNING = {
    "fast": {
        "timeout": 14.0,
        "attempts": 3,
        # 用户在设置里选了 64 线程就按 64 走，只有真正糟糕的网络才降并发：
        # 弱网一多反而互相抢带宽，超时也太短会让分段反复作废。
        "connections": 64,
        "stall": 12.0,
        "workers": 40,
        # 资源文件普遍只有几 KB，瓶颈在请求开销而不是带宽；
        # 只放宽这一类下载的并发，不动全局 workers 上限。
        "asset_workers": 48,
    },
    "normal": {
        "timeout": 12.0,
        "attempts": 3,
        "connections": 64,
        "stall": 20.0,
        "workers": 32,
        "asset_workers": 32,
    },
    "weak": {
        # 弱网只降并发，不再把「超时 × 重试」同时放大：5 次 × 20 秒
        # 会让一条死线路独占近两分钟，用户看到的是越下越慢。
        "timeout": 15.0,
        "attempts": 3,
        "connections": 2,
        "stall": 60.0,
        "workers": 3,
        "asset_workers": 3,
    },
    "offline": {
        "timeout": 10.0,
        "attempts": 2,
        "connections": 1,
        "stall": 45.0,
        "workers": 1,
        "asset_workers": 1,
    },
}

# 按最近结果窗口判断，而不是连续计数：并发下载时成功和失败会交错，
# 单个文件的多条候选全部失败也不该独自把整体降一档。
_WINDOW_SIZE = 20
_DEGRADE_MIN_SAMPLES = 8
_DEGRADE_FAILURE_RATE = 0.6
_RECOVER_MIN_SAMPLES = 8
_RECOVER_SUCCESS_RATE = 0.8

_memo_lock = threading.Lock()
_probe_lock = threading.Lock()
_state_lock = threading.Lock()
_profile: "NetProfile | None" = None
_profiled_at = 0.0
_disk_loaded = False
_outcomes: deque[bool] = deque(maxlen=_WINDOW_SIZE)


@dataclass
class NetProfile:
    level: str = "normal"
    latency_ms: int = 0
    official_ok: bool = True
    bmclapi_ok: bool = True
    updated: float = 0.0
    reason: str = ""
    auto: bool = False

    def describe(self) -> str:
        labels = {
            "fast": "良好",
            "normal": "一般",
            "weak": "较差",
            "offline": "不可用",
        }
        text = f"网络{labels.get(self.level, self.level)}"
        if self.latency_ms > 0:
            text += f"（延迟约 {self.latency_ms} ms）"
        return text


def _clamp_level(level: str) -> str:
    return level if level in LEVELS else "normal"


def _profile_ttl(profile: "NetProfile") -> float:
    if profile.auto:
        return AUTO_TTL
    return OFFLINE_TTL if profile.level == "offline" else PROFILE_TTL


def _read_disk() -> "NetProfile | None":
    global _disk_loaded
    with _memo_lock:
        if _disk_loaded:
            return None
        _disk_loaded = True
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        profile = NetProfile(
            level=_clamp_level(str(data.get("level") or "normal")),
            latency_ms=max(0, int(data.get("latency_ms") or 0)),
            official_ok=bool(data.get("official_ok", True)),
            bmclapi_ok=bool(data.get("bmclapi_ok", True)),
            updated=float(data.get("updated") or 0.0),
            reason=str(data.get("reason") or ""),
            auto=bool(data.get("auto", False)),
        )
    except Exception:
        return None
    if profile.updated and time.time() - profile.updated < _profile_ttl(profile):
        return profile
    return None


def _save_disk(profile: NetProfile) -> None:
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp = CACHE_PATH.with_name(CACHE_PATH.name + ".tmp")
        temp.write_text(
            json.dumps(asdict(profile), ensure_ascii=False), encoding="utf-8"
        )
        temp.replace(CACHE_PATH)
    except Exception:
        pass


def _set_profile(profile: NetProfile) -> None:
    global _profile, _profiled_at
    with _memo_lock:
        _profile = profile
        _profiled_at = time.time()
    _save_disk(profile)


def current() -> NetProfile:
    """不阻塞地拿当前档位：有内存结果用内存，其次读磁盘，最后按 normal。"""
    global _profile, _profiled_at
    with _memo_lock:
        if _profile is not None:
            return _profile
    disk = _read_disk()
    if disk is not None:
        with _memo_lock:
            if _profile is None:
                _profile = disk
                _profiled_at = disk.updated or time.time()
                return disk
        return disk
    return NetProfile(level="normal", reason="尚未探测")


def _probe(url: str) -> tuple[bool, int]:
    started = time.monotonic()
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"DarkittenLauncher/{APP_VERSION} (net-probe)",
            "Range": "bytes=0-0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT) as resp:
            resp.read(1)
        return True, int((time.monotonic() - started) * 1000)
    except Exception:
        return False, 0


def _fresh_enough(profile: "NetProfile | None", now: float) -> bool:
    if profile is None:
        return False
    return now - _profiled_at < _profile_ttl(profile)


def ensure_profile(force: bool = False) -> NetProfile:
    """确保有一个不太旧的探测结果；必要时现场测速（最多约 2.5 秒）。"""
    now = time.time()
    with _memo_lock:
        cached = _profile
        if not force and _fresh_enough(cached, now):
            return cached

    with _probe_lock:
        now = time.time()
        with _memo_lock:
            cached = _profile
            if not force and _fresh_enough(cached, now):
                return cached
        with ThreadPoolExecutor(max_workers=len(PROBE_URLS)) as pool:
            results = list(pool.map(_probe, [url for url, _ in PROBE_URLS]))
        official_ok, official_ms = results[0]
        bmclapi_ok, bmclapi_ms = results[1]
        usable = [
            ms
            for ok, ms in results
            if ok
        ]
        if not usable:
            profile = NetProfile(
                level="offline",
                official_ok=official_ok,
                bmclapi_ok=bmclapi_ok,
                updated=now,
                reason="无法连接官方源和镜像源",
            )
        else:
            best = min(usable)
            if best < 400:
                level = "fast"
            elif best < 1200:
                level = "normal"
            else:
                level = "weak"
            reason = ""
            if not official_ok and bmclapi_ok:
                reason = "官方源不可达，将偏向镜像加速"
            profile = NetProfile(
                level=level,
                latency_ms=best,
                official_ok=official_ok,
                bmclapi_ok=bmclapi_ok,
                updated=now,
                reason=reason,
            )
        _set_profile(profile)
        # 新探测结果覆盖旧档位时，之前的下载结果窗口不再有参考价值。
        _clear_outcomes()
        return profile


def prewarm() -> None:
    """后台测速，让用户真正开始下载时参数已经就绪。"""
    try:
        threading.Thread(
            target=ensure_profile, name="dkl-net-probe", daemon=True
        ).start()
    except Exception:
        pass


def _tuning(profile: NetProfile | None = None) -> dict:
    return dict(_TUNING[_clamp_level((profile or current()).level)])


def timeout() -> float:
    return float(_tuning()["timeout"])


def attempts() -> int:
    return int(_tuning()["attempts"])


def stall_timeout() -> float:
    return float(_tuning()["stall"])


def manifest_timeout() -> float:
    return min(15.0, timeout())


def connections(default: int = 4) -> int:
    """把调用方想要的并发压到当前档位允许的上限。"""
    try:
        value = max(1, int(default))
    except (TypeError, ValueError):
        value = 4
    return max(1, min(value, int(_tuning()["connections"])))


def workers(default: int = 8) -> int:
    try:
        value = max(1, int(default))
    except (TypeError, ValueError):
        value = 8
    return max(1, min(value, int(_tuning()["workers"])))


def asset_workers(default: int = 8) -> int:
    """资源小文件专用并发：只影响资源补全，不动全局 worker 上限。"""
    try:
        value = max(1, int(default))
    except (TypeError, ValueError):
        value = 8
    tuning = _tuning()
    cap = tuning.get("asset_workers", tuning["workers"])
    return max(1, min(value, int(cap)))


def prefer_cache() -> bool:
    """完全离线时，宁可先读旧缓存也不要干等网络超时。"""
    return current().level == "offline"


def _step(delta: int, floor: str | None = None) -> None:
    profile = current()
    if delta < 0 and profile.level == "offline":
        # offline 只由探测结果解除。下载失败只能说明仍然不可用，
        # 不能借 floor="weak" 反向把档位升上去。
        return
    try:
        index = LEVELS.index(profile.level)
    except ValueError:
        index = 2
    index = max(0, min(len(LEVELS) - 1, index + delta))
    if floor in LEVELS:
        # 下载失败只能把档位压到 weak；offline 应该由探测结果判定，
        # 几个文件失败不足以说明整个网络不可用。
        index = max(index, LEVELS.index(floor))
    level = LEVELS[index]
    if level == profile.level:
        return
    _log.info("网络档位自动调整：%s → %s", profile.level, level)
    _set_profile(
        NetProfile(
            level=level,
            latency_ms=profile.latency_ms,
            official_ok=profile.official_ok,
            bmclapi_ok=profile.bmclapi_ok,
            updated=time.time(),
            reason="根据下载情况自动调整",
            auto=True,
        )
    )


def _clear_outcomes() -> None:
    with _state_lock:
        _outcomes.clear()


def note_success() -> None:
    """一次完整下载成功后调用；最近成功率达到门槛就慢慢恢复并发。"""
    # 探测失败过一次并不代表真的离线：只要还能下载成功，直接跳回
    # normal，不要让整个会话都卡在单连接上。
    was_offline = current().level == "offline"
    with _state_lock:
        _outcomes.append(True)
        sample = len(_outcomes)
        successes = sum(_outcomes)
    if was_offline:
        _clear_outcomes()
        _step(2)
        return
    if (
        sample >= _RECOVER_MIN_SAMPLES
        and successes / sample >= _RECOVER_SUCCESS_RATE
    ):
        _clear_outcomes()
        _step(1)


def note_failure() -> None:
    """一次完整下载失败后调用；最近失败率过高才降档。

    这里按「文件」而不是「候选线路」计数：一个文件的多条镜像全部失败
    只应该记一次失败，避免单文件失败就把整体并发压到弱网档位。
    """
    with _state_lock:
        _outcomes.append(False)
        sample = len(_outcomes)
        failures = sample - sum(_outcomes)
    if (
        sample >= _DEGRADE_MIN_SAMPLES
        and failures / sample >= _DEGRADE_FAILURE_RATE
    ):
        _clear_outcomes()
        _step(-1, floor="weak")
